"""Segment rule language and its SQL compiler (FR-B1).

A segment definition is JSON, not code. That matters twice over: the visual
builder round-trips it, and the segmentation agent (AR-1) can only ever emit a
definition that this module validates and compiles — an agent never writes SQL.

Grammar
-------
Group      {"op": "and" | "or" | "not", "conditions": [ ...nodes... ]}
Attribute  {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"}
Trait      {"type": "trait", "field": "lifetime_value_minor", "operator": "gte", "value": 100000}
Event      {"type": "event", "name": "purchase", "operator": "performed",
            "within_days": 30, "count_gte": 2}
Consent    {"type": "consent", "channel": "email", "status": "granted"}
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, func, not_, or_, select

from packages.schema.models import Consent, Event, Profile
from packages.shared.db import utcnow
from packages.shared.errors import ValidationFailed

COMPARISON_OPERATORS = (
    "eq",
    "neq",
    "gt",
    "gte",
    "lt",
    "lte",
    "contains",
    "starts_with",
    "in",
    "exists",
    "not_exists",
)
EVENT_OPERATORS = ("performed", "not_performed")
GROUP_OPERATORS = ("and", "or", "not")

MAX_DEPTH = 10


def _json_field(column: Any, field: str, value: Any) -> ColumnElement:
    """Type the JSON extraction to match the comparison value.

    JSON columns are untyped until read, so the comparison value decides how to
    cast — otherwise `"5" > "10"` compares as strings and quietly returns wrong
    audiences.
    """
    element = column[field]
    if isinstance(value, bool):
        return element.as_boolean()
    if isinstance(value, (int, float)):
        return element.as_float()
    return element.as_string()


def _comparison(column: Any, node: dict) -> ColumnElement:
    field = node.get("field")
    operator = node.get("operator", "eq")
    value = node.get("value")

    if not field or not isinstance(field, str):
        raise ValidationFailed("condition requires a 'field'", node=node)
    if operator not in COMPARISON_OPERATORS:
        raise ValidationFailed(
            f"unknown operator '{operator}'", allowed=list(COMPARISON_OPERATORS)
        )

    if operator == "exists":
        return column[field].as_string().is_not(None)
    if operator == "not_exists":
        return column[field].as_string().is_(None)

    if operator == "in":
        if not isinstance(value, list) or not value:
            raise ValidationFailed("'in' requires a non-empty list", node=node)
        # A mixed-type list would cast inconsistently; key off the first element.
        return _json_field(column, field, value[0]).in_(value)

    if value is None:
        raise ValidationFailed(f"operator '{operator}' requires a value", node=node)

    element = _json_field(column, field, value)
    if operator == "eq":
        return element == value
    if operator == "neq":
        # A missing key is not "not equal to X" in the sense a marketer means, so
        # require the key to be present.
        return and_(column[field].as_string().is_not(None), element != value)
    if operator == "gt":
        return element > value
    if operator == "gte":
        return element >= value
    if operator == "lt":
        return element < value
    if operator == "lte":
        return element <= value
    if operator == "contains":
        return column[field].as_string().like(f"%{value}%")
    if operator == "starts_with":
        return column[field].as_string().like(f"{value}%")

    raise ValidationFailed(f"unsupported operator '{operator}'")  # pragma: no cover


def _event_condition(org_id: str, node: dict) -> ColumnElement:
    name = node.get("name")
    if not name:
        raise ValidationFailed("event condition requires a 'name'", node=node)

    operator = node.get("operator", "performed")
    if operator not in EVENT_OPERATORS:
        raise ValidationFailed(
            f"unknown event operator '{operator}'", allowed=list(EVENT_OPERATORS)
        )

    filters = [
        Event.org_id == org_id,
        Event.profile_id == Profile.id,
        Event.name == name,
    ]

    within_days = node.get("within_days")
    if within_days is not None:
        if not isinstance(within_days, int) or within_days <= 0:
            raise ValidationFailed("'within_days' must be a positive integer", node=node)
        filters.append(Event.occurred_at >= utcnow() - timedelta(days=within_days))

    for prop_key, prop_value in (node.get("properties") or {}).items():
        filters.append(_json_field(Event.properties, prop_key, prop_value) == prop_value)

    count_gte = node.get("count_gte")
    if count_gte is not None:
        if not isinstance(count_gte, int) or count_gte < 1:
            raise ValidationFailed("'count_gte' must be >= 1", node=node)
        counted = (
            select(func.count(Event.id)).where(and_(*filters)).correlate(Profile).scalar_subquery()
        )
        condition: ColumnElement = counted >= count_gte
    else:
        condition = select(Event.id).where(and_(*filters)).correlate(Profile).exists()

    return not_(condition) if operator == "not_performed" else condition


def _consent_condition(org_id: str, node: dict) -> ColumnElement:
    channel = node.get("channel")
    if not channel:
        raise ValidationFailed("consent condition requires a 'channel'", node=node)
    status = node.get("status", "granted")
    purpose = node.get("purpose", "marketing")

    # "Current consent" is the newest row for the triple, so compare against the
    # latest recorded_at rather than asserting any row exists.
    latest = (
        select(func.max(Consent.recorded_at))
        .where(
            Consent.org_id == org_id,
            Consent.profile_id == Profile.id,
            Consent.channel == channel,
            Consent.purpose == purpose,
        )
        .correlate(Profile)
        .scalar_subquery()
    )
    return (
        select(Consent.id)
        .where(
            Consent.org_id == org_id,
            Consent.profile_id == Profile.id,
            Consent.channel == channel,
            Consent.purpose == purpose,
            Consent.status == status,
            Consent.recorded_at == latest,
        )
        .correlate(Profile)
        .exists()
    )


def compile_node(org_id: str, node: dict, depth: int = 0) -> ColumnElement:
    """Turn one rule node into a SQL predicate over `Profile`."""
    if depth > MAX_DEPTH:
        raise ValidationFailed(f"rule nesting exceeds {MAX_DEPTH} levels")
    if not isinstance(node, dict):
        raise ValidationFailed("each condition must be an object", node=node)

    if "op" in node:
        op = node["op"]
        if op not in GROUP_OPERATORS:
            raise ValidationFailed(
                f"unknown group operator '{op}'", allowed=list(GROUP_OPERATORS)
            )
        conditions = node.get("conditions") or []
        if not conditions:
            raise ValidationFailed(f"'{op}' group needs at least one condition")
        compiled = [compile_node(org_id, child, depth + 1) for child in conditions]
        if op == "and":
            return and_(*compiled)
        if op == "or":
            return or_(*compiled)
        return not_(and_(*compiled))

    node_type = node.get("type")
    if node_type == "attribute":
        return _comparison(Profile.attributes, node)
    if node_type == "trait":
        return _comparison(Profile.traits, node)
    if node_type == "event":
        return _event_condition(org_id, node)
    if node_type == "consent":
        return _consent_condition(org_id, node)

    raise ValidationFailed(
        f"unknown condition type '{node_type}'",
        allowed=["attribute", "trait", "event", "consent"],
    )


def validate(definition: dict) -> dict:
    """Check a definition compiles. Raises `ValidationFailed` with the reason."""
    if not isinstance(definition, dict):
        raise ValidationFailed("segment definition must be an object")
    include = definition.get("include") or definition
    compile_node("validation", include)

    for key in ("exclude_segment_ids",):
        value = definition.get(key)
        if value is not None and not isinstance(value, list):
            raise ValidationFailed(f"'{key}' must be a list")
    return definition


def describe(node: dict) -> str:
    """Plain-language rendering of a rule, for previews and approval screens."""
    if not isinstance(node, dict):
        return str(node)

    if "op" in node:
        joiner = f" {node['op'].upper()} "
        parts = [describe(c) for c in node.get("conditions", [])]
        rendered = joiner.join(parts)
        if node["op"] == "not":
            return f"NOT ({rendered})"
        return f"({rendered})" if len(parts) > 1 else rendered

    node_type = node.get("type")
    if node_type in ("attribute", "trait"):
        operator = node.get("operator", "eq")
        if operator in ("exists", "not_exists"):
            return f"{node.get('field')} {operator.replace('_', ' ')}"
        return f"{node.get('field')} {operator} {node.get('value')!r}"
    if node_type == "event":
        parts = [f"{node.get('operator', 'performed')} '{node.get('name')}'"]
        if node.get("count_gte"):
            parts.append(f"at least {node['count_gte']}x")
        if node.get("within_days"):
            parts.append(f"in the last {node['within_days']} days")
        return " ".join(parts)
    if node_type == "consent":
        return (
            f"consent for {node.get('channel')} is "
            f"{node.get('status', 'granted')}"
        )
    return str(node)

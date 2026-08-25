"""Template rendering for message content (FR-D1, and the base for FR-E1).

Deliberately not a general template language. Marketer-authored templates run
against customer data, so the renderer resolves `{{ attribute }}` placeholders
and does nothing else — no expressions, no attribute traversal into callables,
no code execution.
"""

from __future__ import annotations

import re

_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*(?:\|\s*([^}]*?)\s*)?\}\}")


def render(template: str, context: dict) -> str:
    """Substitute `{{ key }}` and `{{ key | fallback }}` from `context`.

    Dotted keys read nested dicts (`{{ traits.purchase_count }}`). An unresolved
    placeholder with no fallback renders empty rather than leaking the raw
    placeholder into a customer-facing message.
    """
    if not template:
        return ""

    def resolve(match: re.Match[str]) -> str:
        path, fallback = match.group(1), match.group(2)
        value: object = context
        for part in path.split("."):
            if isinstance(value, dict) and part in value:
                value = value[part]
            else:
                value = None
                break
        if value is None or value == "":
            return fallback or ""
        return str(value)

    return _PLACEHOLDER.sub(resolve, template)


def personalisation_context(profile_view: dict) -> dict:
    """Flatten a unified profile into the shape templates address.

    Attributes are exposed at the top level because that is how marketers write
    them (`{{ first_name }}`), with `traits.` and `attributes.` kept available
    for disambiguation.
    """
    attributes = profile_view.get("attributes") or {}
    return {
        **attributes,
        "attributes": attributes,
        "traits": profile_view.get("traits") or {},
        "profile_id": profile_view.get("id"),
    }

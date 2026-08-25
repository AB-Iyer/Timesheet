"""Journey graph definition and validation (FR-C1).

A journey is a JSON node graph, validated before it can be published. Validation
is where a broken journey gets caught — once contacts are enrolled, a dangling
`next` or an unguarded loop is a live incident, so publishing runs every check
here first.

Node types
----------
trigger  {"id","type":"trigger","event":"cart_abandoned","next":"..."}
wait     {"id","type":"wait","duration_hours":2,"next":"..."}
send     {"id","type":"send","channel":"email","subject","body"|"template","next":"..."}
branch   {"id","type":"branch","conditions":[{"if":<rule>,"next":"..."}],"default":"..."}
exit     {"id","type":"exit"}
"""

from __future__ import annotations

from packages.shared.errors import ValidationFailed
from services.channels.base import CHANNELS
from services.segmentation import rules

NODE_TYPES = ("trigger", "wait", "send", "branch", "exit")


def wait_seconds(node: dict) -> int:
    seconds = 0
    seconds += int(node.get("duration_days") or 0) * 86400
    seconds += int(node.get("duration_hours") or 0) * 3600
    seconds += int(node.get("duration_minutes") or 0) * 60
    seconds += int(node.get("duration_seconds") or 0)
    return seconds


def index_nodes(definition: dict) -> dict[str, dict]:
    nodes = definition.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise ValidationFailed("journey needs a non-empty 'nodes' list")

    indexed: dict[str, dict] = {}
    for node in nodes:
        if not isinstance(node, dict):
            raise ValidationFailed("each node must be an object", node=node)
        node_id = node.get("id")
        if not node_id:
            raise ValidationFailed("every node needs an 'id'", node=node)
        if node_id in indexed:
            raise ValidationFailed(f"duplicate node id: {node_id}")
        indexed[node_id] = node
    return indexed


def _successors(node: dict) -> list[str]:
    if node.get("type") == "branch":
        targets = [c.get("next") for c in node.get("conditions") or []]
        if node.get("default"):
            targets.append(node["default"])
        return [t for t in targets if t]
    return [node["next"]] if node.get("next") else []


def _assert_no_unguarded_loop(nodes: dict[str, dict], entry: str) -> None:
    """Reject a cycle containing no wait node.

    Such a loop would advance forever inside a single tick without ever yielding
    or scheduling — a wait is what makes a cycle safe.
    """
    WHITE, GREY, BLACK = 0, 1, 2
    colour = {node_id: WHITE for node_id in nodes}

    def visit(node_id: str, waits_on_path: int) -> None:
        node = nodes[node_id]
        is_wait = node.get("type") == "wait"
        if colour[node_id] == GREY and not is_wait and waits_on_path == 0:
            raise ValidationFailed(
                f"journey contains a loop with no wait step at '{node_id}'",
                node_id=node_id,
            )
        if colour[node_id] != WHITE:
            return
        colour[node_id] = GREY
        for target in _successors(node):
            visit(target, waits_on_path + (1 if is_wait else 0))
        colour[node_id] = BLACK

    visit(entry, 0)


def validate(definition: dict) -> dict:
    """Full pre-publish check. Raises `ValidationFailed` with the first problem."""
    if not isinstance(definition, dict):
        raise ValidationFailed("journey definition must be an object")

    nodes = index_nodes(definition)
    entry = definition.get("entry")
    if not entry:
        raise ValidationFailed("journey needs an 'entry' node id")
    if entry not in nodes:
        raise ValidationFailed(f"entry node '{entry}' is not defined", entry=entry)

    if nodes[entry].get("type") != "trigger":
        raise ValidationFailed("the entry node must be a 'trigger'")

    for node_id, node in nodes.items():
        node_type = node.get("type")
        if node_type not in NODE_TYPES:
            raise ValidationFailed(
                f"node '{node_id}' has unknown type '{node_type}'",
                allowed=list(NODE_TYPES),
            )

        if node_type == "trigger":
            if node_id != entry:
                raise ValidationFailed(
                    f"trigger node '{node_id}' must be the entry node"
                )
            if not node.get("event") and not node.get("segment_id"):
                raise ValidationFailed(
                    f"trigger '{node_id}' needs an 'event' or a 'segment_id'"
                )

        if node_type == "wait" and wait_seconds(node) <= 0:
            raise ValidationFailed(f"wait node '{node_id}' needs a positive duration")

        if node_type == "send":
            channel = node.get("channel")
            if channel not in CHANNELS:
                raise ValidationFailed(
                    f"send node '{node_id}' has invalid channel '{channel}'",
                    allowed=list(CHANNELS),
                )
            if not node.get("body") and not node.get("template"):
                raise ValidationFailed(
                    f"send node '{node_id}' needs a 'body' or a 'template'"
                )

        if node_type == "branch":
            conditions = node.get("conditions") or []
            if not conditions:
                raise ValidationFailed(f"branch '{node_id}' needs at least one condition")
            for condition in conditions:
                if not condition.get("next"):
                    raise ValidationFailed(
                        f"branch '{node_id}' has a condition with no 'next'"
                    )
                rules.validate({"include": condition.get("if") or {}})
            if not node.get("default"):
                raise ValidationFailed(
                    f"branch '{node_id}' needs a 'default' path for non-matching contacts"
                )

        if node_type != "exit":
            for target in _successors(node):
                if target not in nodes:
                    raise ValidationFailed(
                        f"node '{node_id}' points at undefined node '{target}'",
                        target=target,
                    )
            if not _successors(node):
                raise ValidationFailed(
                    f"node '{node_id}' has no outgoing path; use an 'exit' node"
                )

    _assert_no_unguarded_loop(nodes, entry)
    return definition


def trigger_events(definition: dict) -> list[str]:
    entry = definition.get("entry")
    nodes = index_nodes(definition)
    node = nodes.get(entry, {})
    event = node.get("event")
    return [event] if event else []

"""Journey execution (FR-C1, FR-C2, FR-C3).

Run state lives in `journey_runs`, never in memory. `advance` walks one run as
far as it can and then stops — at a future wait, at an exit, or at an error — so
the executor is restartable and a crash mid-journey resumes where it left off.

That is also what makes the Temporal migration (Section 06) mechanical rather
than a rewrite: `_execute_node` is already a set of pure-ish activities keyed by
durable state, so a Temporal workflow can drive the same functions.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.schema.models import Journey, JourneyRun
from packages.shared.audit import record
from packages.shared.auth import Principal
from packages.shared.db import utcnow
from packages.shared.errors import NotFound, ValidationFailed
from packages.shared.ids import new_id
from services.channels import dispatch
from services.journeys import definition as journey_def
from services.segmentation import service as segment_svc

# A single advance() call will not execute more than this many nodes, so a
# pathological definition that slipped past validation still cannot hang a worker.
MAX_STEPS_PER_ADVANCE = 50


def create(
    session: Session,
    principal: Principal,
    name: str,
    definition: dict,
    campaign_id: str | None = None,
) -> Journey:
    principal.require("journey:write")
    journey_def.validate(definition)

    journey = Journey(
        id=new_id("jny"),
        org_id=principal.org_id,
        campaign_id=campaign_id,
        name=name,
        definition=definition,
        status="draft",
        created_by=principal.actor_id,
    )
    session.add(journey)
    session.flush()
    record(
        session,
        principal,
        action="journey.create",
        resource_type="journey",
        resource_id=journey.id,
        name=name,
    )
    return journey


def get(session: Session, org_id: str, journey_id: str) -> Journey:
    journey = session.scalars(
        select(Journey).where(Journey.org_id == org_id, Journey.id == journey_id)
    ).first()
    if journey is None:
        raise NotFound(f"journey not found: {journey_id}", journey_id=journey_id)
    return journey


def publish(session: Session, principal: Principal, journey_id: str) -> Journey:
    """Validate and make a journey live. Agents may draft but not publish (FR-J3)."""
    principal.require("journey:write")
    if principal.is_agent:
        raise ValidationFailed("agents may not publish journeys; a human must approve")

    journey = get(session, principal.org_id, journey_id)
    journey_def.validate(journey.definition)
    journey.status = "published"
    session.flush()
    record(
        session,
        principal,
        action="journey.publish",
        resource_type="journey",
        resource_id=journey.id,
        version=journey.version,
    )
    return journey


def enrol(
    session: Session, principal: Principal, journey_id: str, profile_id: str
) -> JourneyRun | None:
    """Start one profile on a journey. Returns None if already enrolled."""
    journey = get(session, principal.org_id, journey_id)
    if journey.status != "published":
        raise ValidationFailed(
            f"journey '{journey.name}' is not published", status=journey.status
        )

    existing = session.scalars(
        select(JourneyRun).where(
            JourneyRun.journey_id == journey_id, JourneyRun.profile_id == profile_id
        )
    ).first()
    if existing is not None:
        # Re-entry would double-send; a contact runs a journey once.
        return None

    run = JourneyRun(
        id=new_id("jrn"),
        org_id=principal.org_id,
        journey_id=journey_id,
        profile_id=profile_id,
        status="running",
        current_node=journey.definition["entry"],
        context={},
        history=[],
    )
    session.add(run)
    session.flush()
    return run


def _log(run: JourneyRun, node_id: str, outcome: str, **extra: object) -> None:
    entry = {"node": node_id, "outcome": outcome, "at": utcnow().isoformat(), **extra}
    # JSON columns are not mutation-tracked, so rebind rather than append.
    run.history = [*(run.history or []), entry]


def _execute_node(
    session: Session, principal: Principal, run: JourneyRun, journey: Journey, node: dict
) -> str | None:
    """Run one node. Returns the next node id, or None to pause/stop."""
    node_type = node.get("type")
    node_id = node["id"]

    if node_type in ("trigger",):
        _log(run, node_id, "entered")
        return node.get("next")

    if node_type == "wait":
        due = utcnow() + timedelta(seconds=journey_def.wait_seconds(node))
        run.wait_until = due
        run.current_node = node.get("next")
        _log(run, node_id, "waiting", until=due.isoformat())
        return None  # resume on a later tick

    if node_type == "send":
        message = dispatch.send(
            session,
            principal,
            profile_id=run.profile_id,
            channel=node["channel"],
            body=node.get("body", ""),
            subject=node.get("subject"),
            template=node.get("template"),
            payload=node.get("payload"),
            campaign_id=journey.campaign_id,
            journey_id=journey.id,
            purpose=node.get("purpose", "marketing"),
            # Keyed on the run and node, so re-advancing after a crash reuses
            # the same message instead of sending a second one (NFR-7).
            idempotency_key=f"jr:{run.id}:{node_id}",
        )
        _log(run, node_id, message.status, message_id=message.id)
        return node.get("next")

    if node_type == "branch":
        for index, condition in enumerate(node.get("conditions") or []):
            rule = condition.get("if") or {}
            if segment_svc.matches(session, run.org_id, run.profile_id, {"include": rule}):
                _log(run, node_id, "branched", condition=index)
                return condition["next"]
        _log(run, node_id, "branched", condition="default")
        return node["default"]

    if node_type == "exit":
        run.status = "completed"
        run.current_node = None
        run.wait_until = None
        _log(run, node_id, "exited")
        return None

    raise ValidationFailed(f"cannot execute node type '{node_type}'", node_id=node_id)


def advance(session: Session, principal: Principal, run: JourneyRun) -> JourneyRun:
    """Walk a run forward until it must pause."""
    if run.status != "running":
        return run

    journey = get(session, run.org_id, run.journey_id)
    nodes = journey_def.index_nodes(journey.definition)

    if run.wait_until is not None:
        # `wait_until` is stored tz-aware, but SQLite hands it back naive.
        due = run.wait_until
        now = utcnow()
        if due.tzinfo is None:
            due = due.replace(tzinfo=now.tzinfo)
        if due > now:
            return run
        run.wait_until = None

    steps = 0
    while run.status == "running" and run.current_node and steps < MAX_STEPS_PER_ADVANCE:
        node = nodes.get(run.current_node)
        if node is None:
            run.status = "failed"
            _log(run, run.current_node or "?", "missing_node")
            break

        try:
            next_node = _execute_node(session, principal, run, journey, node)
        except Exception as exc:  # noqa: BLE001 - one run must not stop the tick
            run.status = "failed"
            _log(run, node["id"], "error", error=str(exc)[:300])
            break

        steps += 1
        if next_node is None:
            break
        run.current_node = next_node

    run.updated_at = utcnow()
    session.flush()
    return run


def tick(session: Session, principal: Principal, limit: int = 500) -> dict:
    """Advance every run that is due. This is the loop a worker calls."""
    now = utcnow()
    runs = session.scalars(
        select(JourneyRun)
        .where(
            JourneyRun.org_id == principal.org_id,
            JourneyRun.status == "running",
        )
        .limit(limit)
    ).all()

    advanced = 0
    for run in runs:
        due = run.wait_until
        if due is not None:
            if due.tzinfo is None:
                due = due.replace(tzinfo=now.tzinfo)
            if due > now:
                continue
        advance(session, principal, run)
        advanced += 1

    return {"examined": len(runs), "advanced": advanced}


def handle_event(
    session: Session, principal: Principal, event_name: str, profile_id: str
) -> list[JourneyRun]:
    """Enrol a profile into every published journey triggered by `event_name` (FR-C2)."""
    started: list[JourneyRun] = []
    journeys = session.scalars(
        select(Journey).where(
            Journey.org_id == principal.org_id, Journey.status == "published"
        )
    ).all()

    for journey in journeys:
        if event_name not in journey_def.trigger_events(journey.definition):
            continue
        run = enrol(session, principal, journey.id, profile_id)
        if run is not None:
            advance(session, principal, run)
            started.append(run)
    return started


def enrol_segment(
    session: Session, principal: Principal, journey_id: str, segment_id: str
) -> int:
    """Enrol a whole segment and advance each run once."""
    profile_ids = segment_svc.member_ids(session, principal.org_id, segment_id)
    count = 0
    for profile_id in profile_ids:
        run = enrol(session, principal, journey_id, profile_id)
        if run is not None:
            advance(session, principal, run)
            count += 1
    record(
        session,
        principal,
        action="journey.enrol_segment",
        resource_type="journey",
        resource_id=journey_id,
        segment_id=segment_id,
        enrolled=count,
    )
    return count


def runs_for(session: Session, org_id: str, journey_id: str) -> list[JourneyRun]:
    return list(
        session.scalars(
            select(JourneyRun).where(
                JourneyRun.org_id == org_id, JourneyRun.journey_id == journey_id
            )
        ).all()
    )


def active_profile_count(session: Session, org_id: str, journey_id: str) -> int:
    return len(
        [r for r in runs_for(session, org_id, journey_id) if r.status == "running"]
    )


__all__ = [
    "create",
    "get",
    "publish",
    "enrol",
    "advance",
    "tick",
    "handle_event",
    "enrol_segment",
    "runs_for",
    "active_profile_count",
]

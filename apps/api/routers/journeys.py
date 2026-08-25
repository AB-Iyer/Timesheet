"""Module C endpoints — journeys (FR-C1, FR-C2, FR-C3)."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from apps.api.deps import CurrentPrincipal, DbSession
from services.journeys import definition as journey_def
from services.journeys import engine

router = APIRouter(prefix="/v1/journeys", tags=["journeys"])


class JourneyIn(BaseModel):
    name: str
    definition: dict
    campaign_id: str | None = None


def _serialise(journey) -> dict:
    return {
        "id": journey.id,
        "name": journey.name,
        "status": journey.status,
        "version": journey.version,
        "campaign_id": journey.campaign_id,
        "definition": journey.definition,
        "created_at": journey.created_at.isoformat(),
    }


@router.post("/validate")
def validate(body: JourneyIn, principal: CurrentPrincipal) -> dict:
    """Check a journey graph before publishing (FR-C1)."""
    principal.require("journey:read")
    journey_def.validate(body.definition)
    return {"valid": True}


@router.post("")
def create_journey(body: JourneyIn, session: DbSession, principal: CurrentPrincipal) -> dict:
    journey = engine.create(session, principal, body.name, body.definition, body.campaign_id)
    return _serialise(journey)


@router.get("/{journey_id}")
def get_journey(journey_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("journey:read")
    return _serialise(engine.get(session, principal.org_id, journey_id))


@router.post("/{journey_id}/publish")
def publish(journey_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    return _serialise(engine.publish(session, principal, journey_id))


@router.post("/{journey_id}/enrol/{profile_id}")
def enrol(
    journey_id: str, profile_id: str, session: DbSession, principal: CurrentPrincipal
) -> dict:
    principal.require("journey:write")
    run = engine.enrol(session, principal, journey_id, profile_id)
    if run is None:
        return {"enrolled": False, "reason": "already_enrolled"}
    engine.advance(session, principal, run)
    return {"enrolled": True, "run_id": run.id, "status": run.status}


@router.post("/{journey_id}/enrol-segment/{segment_id}")
def enrol_segment(
    journey_id: str, segment_id: str, session: DbSession, principal: CurrentPrincipal
) -> dict:
    principal.require("journey:write")
    count = engine.enrol_segment(session, principal, journey_id, segment_id)
    return {"journey_id": journey_id, "enrolled": count}


@router.post("/tick")
def tick(session: DbSession, principal: CurrentPrincipal) -> dict:
    """Advance every due run. A worker calls this on a schedule."""
    principal.require("journey:write")
    return engine.tick(session, principal)


@router.get("/{journey_id}/runs")
def runs(journey_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("journey:read")
    return {
        "runs": [
            {
                "id": r.id,
                "profile_id": r.profile_id,
                "status": r.status,
                "current_node": r.current_node,
                "wait_until": r.wait_until.isoformat() if r.wait_until else None,
                "history": r.history,
            }
            for r in engine.runs_for(session, principal.org_id, journey_id)
        ]
    }

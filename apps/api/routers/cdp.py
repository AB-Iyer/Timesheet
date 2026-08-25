"""Module A endpoints — ingest, profiles, events (FR-A1, FR-A2, FR-A4, FR-J6)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, UploadFile
from pydantic import BaseModel, Field

from apps.api.deps import CurrentPrincipal, DbSession
from services.cdp import profiles as profile_svc
from services.cdp.ingest import IngestRecord, ingest, records_from_csv
from services.journeys import engine as journey_engine

router = APIRouter(prefix="/v1", tags=["cdp"])


class EventIn(BaseModel):
    identifiers: dict[str, str] = Field(..., description="e.g. {'email': 'a@b.com'}")
    attributes: dict = Field(default_factory=dict)
    event: str | None = None
    properties: dict = Field(default_factory=dict)
    occurred_at: datetime | None = None


class IngestIn(BaseModel):
    records: list[EventIn]
    source: str = "api"


@router.post("/ingest")
def ingest_records(body: IngestIn, session: DbSession, principal: CurrentPrincipal) -> dict:
    """Ingest profiles and events from any source (FR-A1)."""
    records = [
        IngestRecord(
            identifiers=r.identifiers,
            attributes=r.attributes,
            event_name=r.event,
            event_properties=r.properties,
            occurred_at=r.occurred_at,
        )
        for r in body.records
    ]
    result = ingest(session, principal, records, source=body.source)

    # An ingested event is also a journey trigger (FR-C2), so enrolment happens
    # on the same request that recorded the behaviour.
    triggered = 0
    for record, profile_id in zip(
        [r for r in records if r.event_name], result.profile_ids
    ):
        if record.event_name:
            triggered += len(
                journey_engine.handle_event(
                    session, principal, record.event_name, profile_id
                )
            )

    return {**result.as_dict(), "journeys_triggered": triggered}


@router.post("/ingest/csv")
async def ingest_csv(
    session: DbSession,
    principal: CurrentPrincipal,
    file: UploadFile,
    connector: str = "generic_csv",
    event: str | None = None,
) -> dict:
    """Batch import from a CSV upload (FR-A1, FR-A2)."""
    content = (await file.read()).decode("utf-8-sig")
    records = records_from_csv(content, connector=connector, event_name=event)
    result = ingest(session, principal, records, source=f"csv:{connector}")
    return result.as_dict()


@router.get("/profiles/{profile_id}")
def get_profile(profile_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    """The unified customer profile (FR-A4)."""
    principal.require("profile:read")
    return profile_svc.unified_view(session, principal.org_id, profile_id)


@router.post("/profiles/{profile_id}/traits")
def recompute_traits(
    profile_id: str, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """Recompute derived traits (FR-A7)."""
    principal.require("profile:write")
    return profile_svc.recompute_traits(session, principal.org_id, profile_id)

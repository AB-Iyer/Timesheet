"""Module H endpoints — performance and attributed revenue (FR-H1, FR-H4)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel

from apps.api.deps import CurrentPrincipal, DbSession
from services.analytics import queries

router = APIRouter(prefix="/v1/analytics", tags=["analytics"])


class ConversionIn(BaseModel):
    profile_id: str
    value_minor: int
    currency: str = "INR"
    campaign_id: str | None = None
    occurred_at: datetime | None = None


@router.get("/overview")
def overview(session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("analytics:read")
    return queries.overview(session, principal.org_id)


@router.get("/campaigns/{campaign_id}")
def campaign_performance(
    campaign_id: str, session: DbSession, principal: CurrentPrincipal
) -> dict:
    principal.require("analytics:read")
    return queries.campaign_performance(session, principal.org_id, campaign_id)


@router.get("/channels")
def channels(
    session: DbSession, principal: CurrentPrincipal, campaign_id: str | None = None
) -> dict:
    principal.require("analytics:read")
    return {"channels": queries.channel_breakdown(session, principal.org_id, campaign_id)}


@router.post("/conversions")
def record_conversion(
    body: ConversionIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """Record revenue. Attributed last-touch when no campaign is given (FR-H4)."""
    principal.require("event:write")
    conversion = queries.record_conversion(
        session,
        principal.org_id,
        body.profile_id,
        body.value_minor,
        body.currency,
        body.campaign_id,
        body.occurred_at,
    )
    return {
        "id": conversion.id,
        "campaign_id": conversion.campaign_id,
        "value_minor": conversion.value_minor,
        "currency": conversion.currency,
    }

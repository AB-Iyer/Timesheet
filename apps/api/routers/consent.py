"""Consent and suppression endpoints (FR-A6, FR-B4)."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from apps.api.deps import CurrentPrincipal, DbSession
from services.consent import gate, store, suppression

router = APIRouter(prefix="/v1", tags=["consent"])


class ConsentIn(BaseModel):
    channel: str
    status: str
    purpose: str = store.DEFAULT_PURPOSE
    source: str = "api"
    evidence: dict = {}


@router.post("/profiles/{profile_id}/consent")
def set_consent(
    profile_id: str, body: ConsentIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    entry = store.set_consent(
        session,
        principal,
        profile_id,
        channel=body.channel,
        status=body.status,
        purpose=body.purpose,
        source=body.source,
        evidence=body.evidence,
    )
    return {
        "id": entry.id,
        "profile_id": entry.profile_id,
        "channel": entry.channel,
        "purpose": entry.purpose,
        "status": entry.status,
        "recorded_at": entry.recorded_at.isoformat(),
    }


@router.get("/profiles/{profile_id}/consent")
def consent_history(
    profile_id: str, session: DbSession, principal: CurrentPrincipal
) -> dict:
    principal.require("consent:read")
    rows = store.history(session, principal.org_id, profile_id)
    return {
        "profile_id": profile_id,
        "history": [
            {
                "channel": r.channel,
                "purpose": r.purpose,
                "status": r.status,
                "source": r.source,
                "recorded_at": r.recorded_at.isoformat(),
            }
            for r in rows
        ],
    }


@router.get("/profiles/{profile_id}/deliverability")
def check_deliverability(
    profile_id: str,
    session: DbSession,
    principal: CurrentPrincipal,
    channel: str = "email",
    purpose: str = store.DEFAULT_PURPOSE,
) -> dict:
    """Would a send to this contact be allowed right now, and if not, why?"""
    principal.require("consent:read")
    return gate.explain(session, principal.org_id, profile_id, channel, purpose)


class SuppressionIn(BaseModel):
    channel: str
    value: str
    reason: str = suppression.MANUAL


@router.post("/suppressions")
def add_suppression(
    body: SuppressionIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    principal.require("channel:write")
    entry = suppression.suppress(
        session, principal.org_id, body.channel, body.value, body.reason, principal
    )
    return {"id": entry.id, "channel": entry.channel, "value": entry.value}


@router.delete("/suppressions")
def remove_suppression(
    channel: str, value: str, session: DbSession, principal: CurrentPrincipal
) -> dict:
    removed = suppression.unsuppress(session, principal, channel, value)
    return {"removed": removed}

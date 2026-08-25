"""Campaign and approval endpoints (FR-J3)."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from apps.api.deps import CurrentPrincipal, DbSession
from services.campaigns import service as campaign_svc
from services.governance import approvals

router = APIRouter(prefix="/v1", tags=["campaigns"])


class CampaignIn(BaseModel):
    name: str
    goal: str | None = None
    brief: dict = {}


class LaunchIn(BaseModel):
    journey_id: str
    segment_id: str


class DecisionIn(BaseModel):
    approved: bool
    reason: str | None = None


def _serialise(campaign) -> dict:
    return {
        "id": campaign.id,
        "name": campaign.name,
        "goal": campaign.goal,
        "brief": campaign.brief,
        "status": campaign.status,
        "origin": campaign.origin,
        "created_by": campaign.created_by,
        "created_at": campaign.created_at.isoformat(),
    }


@router.post("/campaigns")
def create_campaign(body: CampaignIn, session: DbSession, principal: CurrentPrincipal) -> dict:
    campaign = campaign_svc.create(session, principal, body.name, body.goal, body.brief)
    return _serialise(campaign)


@router.get("/campaigns")
def list_campaigns(session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("campaign:read")
    return {
        "campaigns": [
            _serialise(c) for c in campaign_svc.list_campaigns(session, principal.org_id)
        ]
    }


@router.get("/campaigns/{campaign_id}")
def get_campaign(campaign_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("campaign:read")
    return _serialise(campaign_svc.get(session, principal.org_id, campaign_id))


@router.post("/campaigns/{campaign_id}/launch")
def launch(
    campaign_id: str, body: LaunchIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """Go live. Refuses agent-drafted campaigns without an approval (FR-J3)."""
    return campaign_svc.launch(
        session, principal, campaign_id, body.journey_id, body.segment_id
    )


@router.get("/approvals")
def pending_approvals(session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("approval:decide")
    return {
        "approvals": [
            {
                "id": a.id,
                "resource_type": a.resource_type,
                "resource_id": a.resource_id,
                "requested_by": a.requested_by,
                "payload": a.payload,
                "created_at": a.created_at.isoformat(),
            }
            for a in approvals.pending_for(session, principal.org_id)
        ]
    }


@router.post("/approvals/{approval_id}/decide")
def decide(
    approval_id: str, body: DecisionIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    approval = approvals.decide(
        session, principal, approval_id, body.approved, body.reason
    )
    return {
        "id": approval.id,
        "status": approval.status,
        "decided_by": approval.decided_by,
        "decided_at": approval.decided_at.isoformat() if approval.decided_at else None,
    }

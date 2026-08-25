"""Campaign lifecycle and launch.

A campaign ties a segment to a journey. `launch()` is the point where everything
the platform promises has to already be true — the audience is confirmed, the
journey validates, and anything an agent drafted carries a human approval.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.schema.models import Campaign
from packages.shared.audit import record
from packages.shared.auth import Principal
from packages.shared.errors import ApprovalRequired, NotFound, ValidationFailed
from packages.shared.ids import new_id
from services.governance import approvals
from services.journeys import engine as journey_engine
from services.segmentation import service as segment_svc


def create(
    session: Session,
    principal: Principal,
    name: str,
    goal: str | None = None,
    brief: dict | None = None,
    origin: str = "human",
) -> Campaign:
    principal.require("campaign:write")
    campaign = Campaign(
        id=new_id("cmp"),
        org_id=principal.org_id,
        name=name,
        goal=goal,
        brief=brief or {},
        status="draft",
        origin=origin,
        created_by=principal.actor_id,
    )
    session.add(campaign)
    session.flush()
    record(
        session,
        principal,
        action="campaign.create",
        resource_type="campaign",
        resource_id=campaign.id,
        name=name,
        origin=origin,
    )
    return campaign


def get(session: Session, org_id: str, campaign_id: str) -> Campaign:
    campaign = session.scalars(
        select(Campaign).where(Campaign.org_id == org_id, Campaign.id == campaign_id)
    ).first()
    if campaign is None:
        raise NotFound(f"campaign not found: {campaign_id}", campaign_id=campaign_id)
    return campaign


def launch(
    session: Session, principal: Principal, campaign_id: str, journey_id: str, segment_id: str
) -> dict:
    """Take a campaign live: publish the journey and enrol the audience.

    Refuses an agent-drafted campaign that no human has approved — the last line
    of defence behind FR-J3.
    """
    principal.require("campaign:write")
    if principal.is_agent:
        raise ValidationFailed("agents may not launch campaigns")

    campaign = get(session, principal.org_id, campaign_id)

    if campaign.origin == "agent" and not approvals.is_approved(
        session, principal.org_id, "campaign", campaign.id
    ):
        raise ApprovalRequired(
            "this campaign was drafted by an agent and needs approval before launch",
            campaign_id=campaign.id,
        )

    segment = segment_svc.get(session, principal.org_id, segment_id)
    if segment.status != "active":
        raise ValidationFailed(
            "the audience must be confirmed before launch",
            segment_id=segment.id,
            status=segment.status,
        )

    journey = journey_engine.get(session, principal.org_id, journey_id)
    if journey.status != "published":
        journey_engine.publish(session, principal, journey_id)

    enrolled = journey_engine.enrol_segment(session, principal, journey_id, segment_id)

    campaign.status = "live"
    session.flush()
    record(
        session,
        principal,
        action="campaign.launch",
        resource_type="campaign",
        resource_id=campaign.id,
        journey_id=journey_id,
        segment_id=segment_id,
        enrolled=enrolled,
    )
    return {"campaign_id": campaign.id, "enrolled": enrolled, "journey_id": journey_id}


def list_campaigns(session: Session, org_id: str) -> list[Campaign]:
    return list(
        session.scalars(
            select(Campaign)
            .where(Campaign.org_id == org_id)
            .order_by(Campaign.created_at.desc())
        ).all()
    )

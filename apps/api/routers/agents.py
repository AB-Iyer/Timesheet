"""AI agent endpoints (AR-1, AR-2).

Both return drafts. Nothing on this router can put a message in front of a
customer — activation and launch live behind the human endpoints in
`segments.py` and `campaigns.py`.
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from agents.campaign_agent import agent as campaign_agent
from agents.segmentation_agent import agent as segmentation_agent
from apps.api.deps import CurrentPrincipal, DbSession

router = APIRouter(prefix="/v1/agents", tags=["agents"])


class SegmentPromptIn(BaseModel):
    prompt: str
    persist: bool = True


class CampaignGoalIn(BaseModel):
    goal: str
    trigger_event: str = "campaign_enrolled"


@router.post("/segmentation/propose")
def propose_segment(
    body: SegmentPromptIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """AR-1: plain language in, a draft segment with a live count out (FR-B2)."""
    return segmentation_agent.propose(
        session, principal, body.prompt, persist=body.persist
    )


@router.post("/campaign/draft")
def draft_campaign(
    body: CampaignGoalIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """AR-2: a goal in, a brief + audience + journey + content out, pending approval."""
    return campaign_agent.draft(
        session, principal, body.goal, trigger_event=body.trigger_event
    )

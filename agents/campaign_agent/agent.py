"""AR-2 — Campaign Agent (Section 09).

From a goal in plain language, drafts the four artifacts a campaign needs: a
brief, an audience, a journey and the channel content. Everything it produces is
a draft, and a single approval request covers the set — the marketer approves
each artifact by reviewing the bundle, then launches.

The agent runs under the narrow `agent` role, which carries no `message:send`
permission. Even a bug in this file cannot put a message in front of a customer.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from agents.guardrails import brand
from agents.runtime import ollama
from agents.runtime.context import AgentContext
from agents.segmentation_agent import agent as segmentation_agent
from packages.shared.auth import Principal
from packages.shared.errors import ValidationFailed
from services.campaigns import service as campaign_svc
from services.governance import approvals
from services.journeys import definition as journey_def
from services.journeys import engine as journey_engine
from services.segmentation import rules
from services.segmentation import service as segment_svc

AGENT_NAME = "campaign"

SYSTEM_PROMPT = """You are a marketing campaign planner for the KALO Engage platform.
Given a campaign goal, produce a plan as a single JSON object:

{
  "campaign_name": "<short name>",
  "brief": {"objective": "...", "audience_rationale": "...", "success_metric": "..."},
  "audience": {<segment rule node>},
  "steps": [
    {"channel": "email"|"sms"|"whatsapp",
     "wait_hours": <int, 0 for immediate>,
     "subject": "<email only>",
     "body": "<message copy>"}
  ]
}

Segment rule nodes:
  group:     {"op":"and"|"or"|"not","conditions":[<node>,...]}
  attribute: {"type":"attribute","field":"<key>","operator":"<op>","value":<value>}
  trait:     {"type":"trait","field":"<key>","operator":"<op>","value":<value>}
  event:     {"type":"event","name":"<event>","operator":"performed"|"not_performed","within_days":<int>}

Rules:
- Use ONLY the attribute keys, trait keys and event names listed as available.
- 1 to 4 steps. Order them as the customer experiences them.
- Personalise with {{ attribute_key }} placeholders drawn from the available attributes.
- SMS copy must stay under 300 characters.
- Never promise guaranteed returns, risk-free offers or unconditional refunds.
"""

MAX_STEPS = 4


def _build_journey_definition(steps: list[dict], trigger_event: str) -> dict:
    """Turn the agent's linear step list into a validated journey graph."""
    nodes: list[dict] = []
    entry = "start"

    sequence: list[str] = []
    for index, step in enumerate(steps):
        wait_hours = step.get("wait_hours") or 0
        if wait_hours:
            wait_id = f"wait{index}"
            nodes.append(
                {
                    "id": wait_id,
                    "type": "wait",
                    "duration_hours": int(wait_hours),
                    "next": f"send{index}",
                }
            )
            sequence.append(wait_id)
        send_node = {
            "id": f"send{index}",
            "type": "send",
            "channel": step["channel"],
            "body": step.get("body", ""),
        }
        if step.get("subject"):
            send_node["subject"] = step["subject"]
        nodes.append(send_node)
        sequence.append(f"send{index}")

    nodes.append({"id": "exit", "type": "exit"})
    sequence.append("exit")

    nodes.insert(0, {"id": entry, "type": "trigger", "event": trigger_event, "next": sequence[0]})

    # Chain each node to the next in customer order.
    by_id = {node["id"]: node for node in nodes}
    for current, following in zip(sequence, sequence[1:]):
        node = by_id[current]
        if node["type"] != "exit":
            node["next"] = following

    return {"entry": entry, "nodes": nodes}


def draft(
    session: Session,
    principal: Principal,
    goal: str,
    *,
    trigger_event: str = "campaign_enrolled",
) -> dict:
    """Draft a full campaign from a goal. Nothing here is live."""
    principal.require("agent:invoke")
    if not goal or not goal.strip():
        raise ValidationFailed("a campaign goal is required")

    context = AgentContext(
        session=session,
        org_id=principal.org_id,
        agent_name=AGENT_NAME,
        requested_by=principal.actor_id,
    )

    schema = segmentation_agent.available_schema(session, principal.org_id)
    completion = context.complete(
        task="reasoning",
        system=SYSTEM_PROMPT,
        json_mode=True,
        prompt=(
            f"Available profile attributes: {schema['attributes']}\n"
            f"Available computed traits: {schema['traits']}\n"
            f"Available event names: {schema['events']}\n\n"
            f"Campaign goal: {goal}"
        ),
    )
    plan = ollama.parse_json(completion.text, what="campaign plan")

    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValidationFailed(
            "agent plan has no steps", excerpt=completion.text[:200]
        )
    if len(steps) > MAX_STEPS:
        raise ValidationFailed(f"agent proposed more than {MAX_STEPS} steps")

    audience_node = plan.get("audience")
    if not isinstance(audience_node, dict):
        raise ValidationFailed("agent plan has no 'audience' rule")
    audience = {"include": audience_node}
    rules.validate(audience)

    # --- guardrails before anything is written (FR-J4) ---------------------
    violations: list[str] = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or not step.get("channel"):
            raise ValidationFailed(f"step {index} is missing a channel")
        report = brand.check(
            session, principal.org_id, step.get("body", ""), step["channel"]
        )
        if not report.passed:
            violations.extend(f"step {index}: {v}" for v in report.violations)
    if violations:
        raise ValidationFailed(
            "agent content failed brand guardrails", violations=violations
        )

    journey_definition = _build_journey_definition(steps, trigger_event)
    # Validate before persisting so a malformed plan never becomes a stored draft.
    journey_def.validate(journey_definition)

    # --- persist as drafts -------------------------------------------------
    agent_principal = context.principal
    campaign_name = str(plan.get("campaign_name") or "Agent campaign")[:200]

    campaign = campaign_svc.create(
        session,
        agent_principal,
        name=campaign_name,
        goal=goal,
        brief=plan.get("brief") or {},
        origin="agent",
    )

    segment_proposal = _propose_audience(session, agent_principal, campaign_name, audience, goal)

    journey = journey_engine.create(
        session,
        agent_principal,
        name=f"{campaign_name} journey",
        definition=journey_definition,
        campaign_id=campaign.id,
    )

    approval = approvals.request(
        session,
        agent_principal,
        resource_type="campaign",
        resource_id=campaign.id,
        payload={
            "goal": goal,
            # The agent is the requester of record, so keep the human who asked
            # for the draft on the approval too (AR-NFR1 attributability).
            "requested_by_human": principal.actor_id,
            "brief": plan.get("brief") or {},
            "segment_id": segment_proposal["segment_id"],
            "audience_description": segment_proposal["description"],
            "audience_count": segment_proposal["count"],
            "journey_id": journey.id,
            "steps": steps,
            "model": completion.model,
        },
    )

    context.audit(
        "agent.campaign.draft",
        "campaign",
        campaign.id,
        goal=goal[:300],
        journey_id=journey.id,
        segment_id=segment_proposal["segment_id"],
        approval_id=approval.id,
        model=completion.model,
    )
    session.flush()

    return {
        "campaign_id": campaign.id,
        "campaign_name": campaign_name,
        "brief": plan.get("brief") or {},
        "segment_id": segment_proposal["segment_id"],
        "audience_description": segment_proposal["description"],
        "audience_count": segment_proposal["count"],
        "journey_id": journey.id,
        "journey_definition": journey_definition,
        "steps": steps,
        "approval_id": approval.id,
        "status": "awaiting_approval",
        "model": completion.model,
    }


def _propose_audience(
    session: Session, agent_principal: Principal, campaign_name: str, audience: dict, goal: str
) -> dict:
    """Store the audience the plan called for as a draft segment."""
    preview = segment_svc.preview(session, agent_principal.org_id, audience)
    segment = segment_svc.create(
        session,
        agent_principal,
        name=f"{campaign_name} audience",
        definition=audience,
        description=f"Proposed by AR-2 from: {goal[:300]}",
        origin="agent",
    )
    segment.last_count = preview["count"]
    session.flush()
    return {
        "segment_id": segment.id,
        "count": preview["count"],
        "description": preview["description"],
    }

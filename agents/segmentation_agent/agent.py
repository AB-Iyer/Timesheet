"""AR-1 — Segmentation Agent (FR-B2).

Turns a plain-language audience description into a segment definition. The agent
never writes SQL and never activates anything: it emits a rule document, which
`services.segmentation.rules` validates and compiles, and the marketer confirms
after seeing a real count. That is the Section 09 guardrail — *preview and
confirm before activation* — expressed in the flow rather than in a comment.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from agents.runtime import ollama
from agents.runtime.context import AgentContext
from packages.schema.models import AttributeDefinition, Event, Profile
from packages.shared.auth import Principal
from packages.shared.errors import ValidationFailed
from services.segmentation import rules
from services.segmentation import service as segment_svc

AGENT_NAME = "segmentation"

SYSTEM_PROMPT = """You translate a marketer's plain-language audience description \
into a JSON segment rule for the KALO Engage platform.

Return ONLY a JSON object of this shape:
{"name": "<short segment name>", "definition": {<rule node>}}

Rule nodes:
  group:     {"op": "and"|"or"|"not", "conditions": [<node>, ...]}
  attribute: {"type":"attribute","field":"<key>","operator":"<op>","value":<value>}
  trait:     {"type":"trait","field":"<key>","operator":"<op>","value":<value>}
  event:     {"type":"event","name":"<event>","operator":"performed"|"not_performed",
              "within_days":<int optional>,"count_gte":<int optional>}
  consent:   {"type":"consent","channel":"email"|"sms"|"whatsapp","status":"granted"}

Comparison operators: eq, neq, gt, gte, lt, lte, contains, starts_with, in, exists, not_exists.

Rules:
- Use ONLY the attribute keys, trait keys and event names listed as available.
- Money values are integers in minor units (paise).
- Prefer a top-level {"op":"and", ...} group.
- Do not invent fields. If the request cannot be expressed with the available
  data, return {"error":"<what is missing>"}.
"""


def available_schema(session: Session, org_id: str, limit: int = 40) -> dict:
    """What the agent is allowed to reference.

    Grounding the prompt in the org's actual keys is what stops the model
    inventing a `customer_segment` field that no profile has.
    """
    attribute_keys: set[str] = set()
    trait_keys: set[str] = set()

    for attributes, traits in session.execute(
        select(Profile.attributes, Profile.traits)
        .where(Profile.org_id == org_id, Profile.merged_into_id.is_(None))
        .limit(500)
    ):
        if isinstance(attributes, dict):
            attribute_keys.update(attributes)
        if isinstance(traits, dict):
            trait_keys.update(traits)

    declared = session.scalars(
        select(AttributeDefinition.key).where(
            AttributeDefinition.org_id == org_id,
            AttributeDefinition.entity == "profile",
        )
    ).all()
    attribute_keys.update(declared)

    event_names = session.scalars(
        select(Event.name).where(Event.org_id == org_id).distinct().limit(limit)
    ).all()

    return {
        "attributes": sorted(attribute_keys)[:limit],
        "traits": sorted(trait_keys)[:limit],
        "events": sorted(event_names),
    }


def propose(
    session: Session,
    principal: Principal,
    prompt: str,
    *,
    persist: bool = True,
) -> dict:
    """Draft a segment from a natural-language prompt.

    Returns the proposed definition with a live count and a plain-language
    read-back. When `persist` is set, the segment is stored as a **draft** that a
    human must activate.
    """
    principal.require("agent:invoke")
    if not prompt or not prompt.strip():
        raise ValidationFailed("prompt is required")

    context = AgentContext(
        session=session,
        org_id=principal.org_id,
        agent_name=AGENT_NAME,
        requested_by=principal.actor_id,
    )

    schema = available_schema(session, principal.org_id)
    completion = context.complete(
        task="reasoning",
        system=SYSTEM_PROMPT,
        json_mode=True,
        prompt=(
            f"Available profile attributes: {schema['attributes']}\n"
            f"Available computed traits: {schema['traits']}\n"
            f"Available event names: {schema['events']}\n\n"
            f"Audience description: {prompt}"
        ),
    )

    payload = ollama.parse_json(completion.text, what="segment proposal")
    if payload.get("error"):
        raise ValidationFailed(
            f"agent could not build this segment: {payload['error']}",
            prompt=prompt,
        )

    definition_node = payload.get("definition")
    if not isinstance(definition_node, dict):
        raise ValidationFailed(
            "agent response is missing a 'definition' object", excerpt=completion.text[:200]
        )

    definition = {"include": definition_node}
    # The compiler is the authority on what is valid, not the model. A rule that
    # does not compile is rejected here rather than surfacing as a wrong audience.
    rules.validate(definition)

    result = segment_svc.preview(session, principal.org_id, definition)
    name = str(payload.get("name") or "Agent segment")[:200]

    proposal = {
        "name": name,
        "definition": definition,
        "description": result["description"],
        "count": result["count"],
        "sample": result["sample"],
        "model": completion.model,
        "requires_confirmation": True,
    }

    if persist:
        segment = segment_svc.create(
            session,
            context.principal,
            name=name,
            definition=definition,
            description=f"Proposed by AR-1 from: {prompt[:300]}",
            origin="agent",
        )
        segment.last_count = result["count"]
        proposal["segment_id"] = segment.id
        proposal["status"] = segment.status
        context.audit(
            "agent.segment.propose",
            "segment",
            segment.id,
            prompt=prompt[:300],
            count=result["count"],
            model=completion.model,
        )
        session.flush()

    return proposal

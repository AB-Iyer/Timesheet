"""AI layer: FR-B2, AR-1, AR-2 and the agent NFRs (Section 07, Section 09)."""

from __future__ import annotations

import pytest

from agents.campaign_agent import agent as campaign_agent
from agents.guardrails import brand
from agents.runtime import ollama
from agents.runtime.context import AgentContext
from agents.segmentation_agent import agent as segmentation_agent
from packages.shared.audit import usage_total
from packages.shared.config import Settings
from packages.shared.errors import CreditLimitExceeded, PermissionDenied, ValidationFailed
from services.cdp import profiles
from services.cdp.ingest import IngestRecord, ingest
from services.consent import store
from services.segmentation import service as segments

GOOD_SEGMENT = {
    "name": "Lapsed Chennai buyers",
    "definition": {
        "op": "and",
        "conditions": [
            {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"},
            {"type": "event", "name": "purchase", "operator": "not_performed", "within_days": 60},
        ],
    },
}

GOOD_CAMPAIGN = {
    "campaign_name": "Win-back Chennai",
    "brief": {"objective": "Reactivate lapsed buyers", "success_metric": "repeat purchase rate"},
    "audience": {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"},
    "steps": [
        {"channel": "email", "wait_hours": 0, "subject": "We miss you, {{ first_name }}", "body": "Come back for 15% off"},
        {"channel": "whatsapp", "wait_hours": 48, "body": "Still thinking about it?"},
    ],
}


@pytest.fixture
def population(session, admin):
    ids = []
    for index, (email, city) in enumerate(
        [("a@x.com", "Chennai"), ("b@x.com", "Chennai"), ("c@x.com", "Mumbai")]
    ):
        result = ingest(
            session,
            admin,
            [
                IngestRecord(
                    identifiers={"email": email, "phone": f"98765100{index}1"},
                    attributes={"city": city, "first_name": email[0].upper()},
                )
            ],
        )
        profile_id = result.profile_ids[0]
        profiles.recompute_traits(session, admin.org_id, profile_id)
        for channel in ("email", "whatsapp"):
            store.set_consent(session, admin, profile_id, channel, "granted")
        ids.append(profile_id)
    return ids


class TestOllamaOnly:
    """Section 07 — application code must never call a paid AI API."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.openai.com/v1",
            "https://api.anthropic.com",
            "https://generativelanguage.googleapis.com",
        ],
    )
    def test_config_rejects_paid_endpoints(self, url):
        with pytest.raises(Exception, match="paid AI API|Section 07"):
            Settings(ollama_base_url=url)

    def test_client_refuses_a_paid_endpoint(self):
        with pytest.raises(ValidationFailed, match="self-hosted Ollama"):
            ollama.OllamaClient(base_url="https://api.openai.com")

    def test_models_resolve_by_task_not_literal(self, settings):
        client = ollama.OllamaClient(base_url="http://localhost:11434")

        assert client.resolve_model("reasoning") == settings.ollama_model_reasoning
        with pytest.raises(ValidationFailed):
            client.resolve_model("no-such-task")


class TestJSONParsing:
    """Model output is untrusted input."""

    def test_plain_json(self):
        assert ollama.parse_json('{"a": 1}') == {"a": 1}

    def test_fenced_json(self):
        assert ollama.parse_json('```json\n{"a": 1}\n```') == {"a": 1}

    def test_json_with_surrounding_prose(self):
        assert ollama.parse_json('Sure! {"a": 1} Hope that helps.') == {"a": 1}

    @pytest.mark.parametrize("text", ["", "   ", "not json at all", "[1,2,3]"])
    def test_unparseable_output_is_rejected(self, text):
        with pytest.raises(ValidationFailed):
            ollama.parse_json(text)


class TestAR1:
    """AR-1 / FR-B2 — prompt in, proposed segment out, marketer confirms."""

    def test_proposal_compiles_counts_and_reads_back(self, session, marketer, population, stub_llm):
        stub_llm({"Audience description": GOOD_SEGMENT})

        proposal = segmentation_agent.propose(session, marketer, "lapsed customers in Chennai")

        assert proposal["count"] == 2
        assert "city eq 'Chennai'" in proposal["description"]
        assert proposal["requires_confirmation"] is True

    def test_proposal_is_a_draft_until_confirmed(self, session, marketer, population, stub_llm):
        stub_llm({"Audience description": GOOD_SEGMENT})

        proposal = segmentation_agent.propose(session, marketer, "lapsed customers")
        segment = segments.get(session, marketer.org_id, proposal["segment_id"])
        assert segment.status == "draft"
        assert segment.origin == "agent"

        segments.activate(session, marketer, segment.id)
        assert segment.status == "active"

    def test_agents_cannot_activate_their_own_segment(self, session, marketer, population, stub_llm):
        stub_llm({"Audience description": GOOD_SEGMENT})
        proposal = segmentation_agent.propose(session, marketer, "lapsed customers")

        agent_ctx = AgentContext(
            session=session, org_id=marketer.org_id, agent_name="segmentation", requested_by="x"
        )
        with pytest.raises(ValidationFailed, match="agents may not activate"):
            segments.activate(session, agent_ctx.principal, proposal["segment_id"])

    def test_the_prompt_is_grounded_in_real_keys(self, session, marketer, population, stub_llm):
        client = stub_llm({"Audience description": GOOD_SEGMENT})
        segmentation_agent.propose(session, marketer, "anything")

        prompt = client.calls[0]["prompt"]
        assert "city" in prompt and "first_name" in prompt

    def test_an_uncompilable_rule_is_rejected(self, session, marketer, population, stub_llm):
        stub_llm({"Audience description": {"name": "bad", "definition": {"type": "attribute", "field": "x", "operator": "teleports", "value": 1}}})

        with pytest.raises(ValidationFailed, match="operator"):
            segmentation_agent.propose(session, marketer, "something impossible")

    def test_the_agent_can_decline(self, session, marketer, population, stub_llm):
        stub_llm({"Audience description": {"error": "no purchase data available"}})

        with pytest.raises(ValidationFailed, match="could not build"):
            segmentation_agent.propose(session, marketer, "customers who like the colour blue")

    def test_empty_prompt_rejected(self, session, marketer):
        with pytest.raises(ValidationFailed):
            segmentation_agent.propose(session, marketer, "   ")


class TestAR2:
    """AR-2 — a goal becomes brief + audience + journey + content, pending approval."""

    def test_draft_produces_every_artifact(self, session, marketer, population, stub_llm):
        stub_llm({"Campaign goal": GOOD_CAMPAIGN})

        draft = campaign_agent.draft(session, marketer, "Win back lapsed Chennai customers")

        assert draft["status"] == "awaiting_approval"
        assert draft["campaign_id"] and draft["segment_id"] and draft["journey_id"]
        assert draft["approval_id"]
        assert draft["audience_count"] == 2
        assert len(draft["steps"]) == 2

    def test_the_generated_journey_is_valid(self, session, marketer, population, stub_llm):
        from services.journeys import definition as journey_def

        stub_llm({"Campaign goal": GOOD_CAMPAIGN})
        draft = campaign_agent.draft(session, marketer, "Win back customers")

        assert journey_def.validate(draft["journey_definition"])
        node_types = [n["type"] for n in draft["journey_definition"]["nodes"]]
        assert node_types.count("wait") == 1, "the 48h step should produce a wait node"

    def test_nothing_is_live_before_approval(self, session, marketer, population, stub_llm):
        from services.campaigns import service as campaign_svc
        from services.journeys import engine

        stub_llm({"Campaign goal": GOOD_CAMPAIGN})
        draft = campaign_agent.draft(session, marketer, "Win back customers")

        assert campaign_svc.get(session, marketer.org_id, draft["campaign_id"]).status == "draft"
        assert segments.get(session, marketer.org_id, draft["segment_id"]).status == "draft"
        assert engine.get(session, marketer.org_id, draft["journey_id"]).status == "draft"

    def test_no_messages_are_sent_while_drafting(self, session, marketer, population, stub_llm, outbox):
        stub_llm({"Campaign goal": GOOD_CAMPAIGN})
        campaign_agent.draft(session, marketer, "Win back customers")

        assert outbox == []

    def test_off_brand_copy_is_refused(self, session, marketer, population, stub_llm):
        bad = {**GOOD_CAMPAIGN, "steps": [
            {"channel": "email", "wait_hours": 0, "subject": "Offer", "body": "Guaranteed returns, risk-free!"}
        ]}
        stub_llm({"Campaign goal": bad})

        with pytest.raises(ValidationFailed, match="guardrails"):
            campaign_agent.draft(session, marketer, "Win back customers")

    def test_a_plan_with_no_steps_is_rejected(self, session, marketer, population, stub_llm):
        stub_llm({"Campaign goal": {**GOOD_CAMPAIGN, "steps": []}})

        with pytest.raises(ValidationFailed, match="no steps"):
            campaign_agent.draft(session, marketer, "Win back customers")

    def test_too_many_steps_rejected(self, session, marketer, population, stub_llm):
        step = {"channel": "email", "wait_hours": 1, "subject": "s", "body": "b"}
        stub_llm({"Campaign goal": {**GOOD_CAMPAIGN, "steps": [step] * 9}})

        with pytest.raises(ValidationFailed, match="more than"):
            campaign_agent.draft(session, marketer, "Win back customers")


class TestAgentNFRs:
    def test_agents_lack_send_permission(self, org):
        """AR-NFR2 — an agent principal cannot reach the send path."""
        from packages.shared.auth import agent_principal

        principal = agent_principal(org.id, "campaign")
        assert not principal.has("message:send")
        with pytest.raises(PermissionDenied):
            principal.require("message:send")

    def test_every_call_is_metered(self, session, marketer, population, stub_llm):
        """AR-NFR4 — agent actions consume credits."""
        stub_llm({"Audience description": GOOD_SEGMENT})
        assert usage_total(session, marketer.org_id, "agent_action") == 0

        segmentation_agent.propose(session, marketer, "lapsed customers")

        assert usage_total(session, marketer.org_id, "agent_action") == 1

    def test_credit_limit_stops_further_calls(self, session, marketer, org, population, stub_llm):
        """NFR-12 — per-account caps on AI spend."""
        stub_llm({"Audience description": GOOD_SEGMENT})
        org.settings = {"agent_credit_limit": 1}
        session.flush()

        segmentation_agent.propose(session, marketer, "first call")
        with pytest.raises(CreditLimitExceeded):
            segmentation_agent.propose(session, marketer, "second call")

    def test_agent_actions_are_audited_as_agent(self, session, marketer, population, stub_llm):
        """AR-NFR1 — attributable, and distinguishable from human action."""
        from sqlalchemy import select

        from packages.schema.models import AuditLog

        stub_llm({"Audience description": GOOD_SEGMENT})
        segmentation_agent.propose(session, marketer, "lapsed customers")

        entries = session.scalars(
            select(AuditLog).where(AuditLog.action == "agent.segment.propose")
        ).all()
        assert len(entries) == 1
        assert entries[0].actor_type == "agent"
        assert entries[0].details["requested_by"] == marketer.actor_id

    def test_analyst_cannot_invoke_agents(self, session, analyst):
        """FR-J1 — read-only roles stay read-only."""
        with pytest.raises(PermissionDenied):
            segmentation_agent.propose(session, analyst, "anything")


class TestGuardrails:
    """FR-J4 — output conforms to configured brand rules."""

    def test_universal_banned_phrases(self, session, org):
        report = brand.check(session, org.id, "Totally risk-free!", "email")
        assert not report.passed

    def test_org_specific_rules(self, session, org):
        org.settings = {"brand_guardrails": {"banned_phrases": ["cheap"], "required_phrases": ["T&Cs apply"]}}
        session.flush()

        assert not brand.check(session, org.id, "Get it cheap. T&Cs apply", "email").passed
        assert not brand.check(session, org.id, "A fine offer", "email").passed
        assert brand.check(session, org.id, "A fine offer. T&Cs apply", "email").passed

    def test_channel_length_limits(self, session, org):
        assert not brand.check(session, org.id, "x" * 400, "sms").passed
        assert brand.check(session, org.id, "x" * 400, "email").passed

    def test_empty_content_fails(self, session, org):
        assert not brand.check(session, org.id, "", "email").passed

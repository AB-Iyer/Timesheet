"""End-to-end over the public API (FR-J6), proving the MVP definition of done.

Section 12 states it: *a marketer can connect a data source, build an audience
(including by prompt), create a campaign with the Campaign Agent, run a
cross-channel journey across email + WhatsApp + SMS, have consent respected at
every send, and see performance plus attributed revenue — with approval gates and
audit logging in place.*

`test_mvp_definition_of_done` walks exactly that, through HTTP.
"""

from __future__ import annotations

import io
import json

from agents.runtime import ollama

CAMPAIGN_PLAN = {
    "campaign_name": "Win-back Chennai",
    "brief": {"objective": "Reactivate lapsed buyers", "success_metric": "repeat purchases"},
    "audience": {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"},
    "steps": [
        {"channel": "email", "wait_hours": 0, "subject": "We miss you, {{ first_name }}", "body": "Come back for 15% off"},
    ],
}

SEGMENT_PLAN = {
    "name": "Chennai shoppers",
    "definition": {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"},
}


class TestAuth:
    """FR-J1 over HTTP."""

    def test_no_token_is_rejected(self, api):
        assert api.get("/v1/segments").status_code == 401

    def test_garbage_token_is_rejected(self, api):
        response = api.get("/v1/segments", headers={"Authorization": "Bearer nope"})
        assert response.status_code == 401

    def test_analyst_cannot_send(self, api):
        response = api.post(
            "/v1/messages/send",
            json={"profile_id": "prof_x", "channel": "email", "body": "hi"},
            headers=api.auth_as("analyst"),
        )
        assert response.status_code == 403

    def test_health_needs_no_auth(self, api):
        body = api.get("/health").json()
        assert body["ai_runtime"] == "ollama"
        assert body["region"] == "ap-south-1"


class TestErrorMapping:
    def test_domain_errors_become_useful_http(self, api):
        response = api.get("/v1/profiles/prof_missing", headers=api.auth_as("admin"))

        assert response.status_code == 404
        assert response.json()["error"] == "not_found"

    def test_invalid_segment_rule_is_422(self, api):
        response = api.post(
            "/v1/segments/preview",
            json={"definition": {"include": {"type": "attribute", "field": "x", "operator": "??"}}},
            headers=api.auth_as("marketer"),
        )

        assert response.status_code == 422
        assert response.json()["error"] == "validation_failed"


class TestIngestEndpoints:
    def test_csv_upload(self, api):
        csv_bytes = b"email,first_name,city\nasha@x.com,Asha,Pune\nbala@x.com,Bala,Kochi\n"
        response = api.post(
            "/v1/ingest/csv",
            files={"file": ("contacts.csv", io.BytesIO(csv_bytes), "text/csv")},
            headers=api.auth_as("admin"),
        )

        assert response.status_code == 200
        assert response.json()["profiles_created"] == 2

    def test_deliverability_explains_a_block(self, api):
        created = api.post(
            "/v1/ingest",
            json={"records": [{"identifiers": {"email": "quiet@x.com"}}]},
            headers=api.auth_as("admin"),
        ).json()
        assert created["profiles_created"] == 1

        profile_id = api.post(
            "/v1/segments/preview",
            json={"definition": {"include": {"type": "attribute", "field": "x", "operator": "not_exists"}}},
            headers=api.auth_as("marketer"),
        ).json()["sample"][0]["id"]

        verdict = api.get(
            f"/v1/profiles/{profile_id}/deliverability?channel=email",
            headers=api.auth_as("marketer"),
        ).json()

        assert verdict["allowed"] is False
        assert verdict["reason"] == "consent_denied"


def test_mvp_definition_of_done(api, session, outbox):
    """The whole Phase 1 promise, over HTTP, in order."""
    admin = api.auth_as("admin")
    marketer = api.auth_as("marketer")

    # 1. Connect a data source ------------------------------------------------
    csv_bytes = (
        b"email,phone,first_name,city\n"
        b"meera@x.com,9876500101,Meera,Chennai\n"
        b"rohan@x.com,9876500102,Rohan,Chennai\n"
        b"anjali@x.com,9876500103,Anjali,Mumbai\n"
    )
    ingested = api.post(
        "/v1/ingest/csv",
        files={"file": ("contacts.csv", io.BytesIO(csv_bytes), "text/csv")},
        headers=admin,
    ).json()
    assert ingested["profiles_created"] == 3

    profile_ids = api.post(
        "/v1/segments/preview",
        json={"definition": {"include": {"type": "attribute", "field": "city", "operator": "exists"}}},
        headers=marketer,
    ).json()
    assert profile_ids["count"] == 3
    ids = {p["attributes"]["first_name"]: p["id"] for p in profile_ids["sample"]}

    # 2. Consent, captured per channel ---------------------------------------
    for name in ("Meera", "Rohan"):
        for channel in ("email", "whatsapp", "sms"):
            assert (
                api.post(
                    f"/v1/profiles/{ids[name]}/consent",
                    json={"channel": channel, "status": "granted", "source": "signup_form"},
                    headers=admin,
                ).status_code
                == 200
            )
    # Anjali is deliberately left without consent.

    # 3. Build an audience by prompt (FR-B2, AR-1) ---------------------------
    ollama.set_client(ollama.StubLLM({"Audience description": json.dumps(SEGMENT_PLAN)}))
    proposal = api.post(
        "/v1/agents/segmentation/propose",
        json={"prompt": "shoppers in Chennai"},
        headers=marketer,
    ).json()

    assert proposal["count"] == 2
    assert proposal["status"] == "draft", "an agent segment must await confirmation"

    activated = api.post(
        f"/v1/segments/{proposal['segment_id']}/activate", headers=marketer
    ).json()
    assert activated["status"] == "active"

    # 4. Draft a campaign with AR-2 ------------------------------------------
    ollama.set_client(ollama.StubLLM({"Campaign goal": json.dumps(CAMPAIGN_PLAN)}))
    draft = api.post(
        "/v1/agents/campaign/draft",
        json={"goal": "Win back lapsed Chennai customers", "trigger_event": "winback"},
        headers=marketer,
    ).json()

    assert draft["status"] == "awaiting_approval"
    assert outbox == [], "drafting must not send anything"

    # 5. The approval gate holds (FR-J3) -------------------------------------
    premature = api.post(
        f"/v1/campaigns/{draft['campaign_id']}/launch",
        json={"journey_id": draft["journey_id"], "segment_id": activated["id"]},
        headers=marketer,
    )
    assert premature.status_code == 409
    assert premature.json()["error"] == "approval_required"

    pending = api.get("/v1/approvals", headers=admin).json()["approvals"]
    assert len(pending) == 1

    decision = api.post(
        f"/v1/approvals/{pending[0]['id']}/decide",
        json={"approved": True, "reason": "on brand"},
        headers=admin,
    ).json()
    assert decision["status"] == "approved"

    # 6. Launch a cross-channel journey --------------------------------------
    journey_definition = {
        "entry": "start",
        "nodes": [
            {"id": "start", "type": "trigger", "event": "winback", "next": "mail"},
            {"id": "mail", "type": "send", "channel": "email",
             "subject": "We miss you, {{ first_name }}", "body": "15% off in {{ city }}", "next": "wa"},
            {"id": "wa", "type": "send", "channel": "whatsapp", "template": "winback_offer", "next": "sms"},
            {"id": "sms", "type": "send", "channel": "sms", "body": "Your code: WELCOME15", "next": "done"},
            {"id": "done", "type": "exit"},
        ],
    }
    journey = api.post(
        "/v1/journeys",
        json={"name": "Win-back", "definition": journey_definition, "campaign_id": draft["campaign_id"]},
        headers=marketer,
    ).json()
    api.post(f"/v1/journeys/{journey['id']}/publish", headers=marketer)

    launched = api.post(
        f"/v1/campaigns/{draft['campaign_id']}/launch",
        json={"journey_id": journey["id"], "segment_id": activated["id"]},
        headers=marketer,
    ).json()
    assert launched["enrolled"] == 2

    # 7. Consent was respected at every send ---------------------------------
    channels_sent = [m.channel for m in outbox]
    assert channels_sent.count("email") == 2
    assert channels_sent.count("whatsapp") == 2
    assert channels_sent.count("sms") == 2
    assert all("Anjali" not in (m.body or "") for m in outbox)

    personalised = [m for m in outbox if m.channel == "email"]
    assert {m.subject for m in personalised} == {"We miss you, Meera", "We miss you, Rohan"}
    assert all("Chennai" in m.body for m in personalised)

    # A contact without consent gets nothing, and the block is recorded.
    blocked = api.post(
        "/v1/messages/send",
        json={
            "profile_id": ids["Anjali"],
            "channel": "email",
            "subject": "Hi",
            "body": "Hi",
            "campaign_id": draft["campaign_id"],
        },
        headers=marketer,
    ).json()
    assert blocked["status"] == "suppressed"
    assert blocked["error"].startswith("consent_denied")

    # 8. Performance and attributed revenue (FR-H1, FR-H4) -------------------
    sent_messages = [
        api.get(f"/v1/messages/{blocked['id']}", headers=marketer).json(),
    ]
    assert sent_messages[0]["status"] == "suppressed"

    from sqlalchemy import select

    from packages.schema.models import Message

    email_message = session.scalars(
        select(Message).where(Message.channel == "email", Message.status == "sent")
    ).first()
    api.post(f"/v1/track/{email_message.id}/click", headers=marketer)

    api.post(
        "/v1/analytics/conversions",
        json={"profile_id": email_message.profile_id, "value_minor": 450000},
        headers=admin,
    )

    report = api.get(
        f"/v1/analytics/campaigns/{draft['campaign_id']}", headers=marketer
    ).json()

    assert report["messages"]["sent"] == 6
    assert report["messages"]["suppressed"] == 1
    assert report["engagement"]["clicks"] == 1
    assert report["revenue"]["attributed_revenue_minor"] == 450000

    # 9. Audit logging is in place (FR-J2) -----------------------------------
    audit = api.get("/v1/admin/audit?limit=200", headers=admin).json()["entries"]
    actions = {entry["action"] for entry in audit}

    assert {"cdp.ingest", "consent.set", "message.sent", "message.blocked",
            "approval.approved", "campaign.launch"} <= actions
    assert any(entry["actor_type"] == "agent" for entry in audit)

    # 10. Usage is metered (AR-NFR4) -----------------------------------------
    usage = api.get("/v1/admin/usage", headers=admin).json()
    assert usage["messages"] == 6
    assert usage["agent_actions"] == 2


class TestProviderSwap:
    """FR-D6 over HTTP — rebinding a provider needs no journey change."""

    def test_rebinding_a_channel(self, api):
        response = api.post(
            "/v1/admin/channels",
            json={"channel": "email", "provider": "console", "priority": 5, "config": {}},
            headers=api.auth_as("admin"),
        )

        assert response.status_code == 200
        assert response.json()["priority"] == 5


class TestCustomAttributes:
    """DR-1 over HTTP."""

    def test_declaring_a_custom_attribute(self, api):
        response = api.post(
            "/v1/admin/attributes",
            json={"key": "loyalty_tier", "data_type": "string", "label": "Loyalty tier"},
            headers=api.auth_as("admin"),
        )

        assert response.status_code == 200
        assert response.json()["key"] == "loyalty_tier"


class TestInboundReplies:
    """FR-D2 — replies are received and logged."""

    def test_a_whatsapp_reply_links_to_its_profile(self, api):
        api.post(
            "/v1/ingest",
            json={"records": [{"identifiers": {"phone": "9876500111"}}]},
            headers=api.auth_as("admin"),
        )

        response = api.post(
            "/v1/webhooks/inbound",
            json={"channel": "whatsapp", "sender": "+919876500111", "body": "Do you ship to Kochi?"},
            headers=api.auth_as("admin"),
        ).json()

        assert response["profile_id"] is not None
        assert response["channel"] == "whatsapp"

    def test_an_unknown_sender_is_still_logged(self, api):
        response = api.post(
            "/v1/webhooks/inbound",
            json={"channel": "email", "sender": "not a valid address", "body": "hello"},
            headers=api.auth_as("admin"),
        ).json()

        assert response["id"]
        assert response["profile_id"] is None

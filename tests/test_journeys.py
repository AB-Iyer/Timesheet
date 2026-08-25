"""Module C acceptance criteria (FR-C1, FR-C2, FR-C3)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from packages.shared.db import utcnow
from packages.shared.errors import ValidationFailed
from services.cdp.ingest import IngestRecord, ingest
from services.consent import store
from services.journeys import definition as journey_def
from services.journeys import engine


@pytest.fixture
def contact(session, admin):
    result = ingest(
        session,
        admin,
        [
            IngestRecord(
                identifiers={"email": "gita@example.com", "phone": "9876500040"},
                attributes={"first_name": "Gita", "tier": "gold"},
            )
        ],
    )
    profile_id = result.profile_ids[0]
    for channel in ("email", "sms", "whatsapp"):
        store.set_consent(session, admin, profile_id, channel, "granted")
    return profile_id


CROSS_CHANNEL = {
    "entry": "start",
    "nodes": [
        {"id": "start", "type": "trigger", "event": "cart_abandoned", "next": "mail"},
        {"id": "mail", "type": "send", "channel": "email", "subject": "Hi {{ first_name }}", "body": "Your cart", "next": "split"},
        {
            "id": "split",
            "type": "branch",
            "conditions": [
                {"if": {"type": "attribute", "field": "tier", "operator": "eq", "value": "gold"}, "next": "wa"}
            ],
            "default": "sms",
        },
        {"id": "wa", "type": "send", "channel": "whatsapp", "template": "cart_reminder", "next": "done"},
        {"id": "sms", "type": "send", "channel": "sms", "body": "Your cart awaits", "next": "done"},
        {"id": "done", "type": "exit"},
    ],
}


class TestFRC1:
    """FR-C1 — journeys are validated before publish."""

    def test_valid_definition_passes(self):
        assert journey_def.validate(CROSS_CHANNEL) is CROSS_CHANNEL

    @pytest.mark.parametrize(
        "definition,expected",
        [
            ({"entry": "a", "nodes": [{"id": "a", "type": "trigger", "event": "e", "next": "ghost"}]}, "undefined node"),
            ({"entry": "a", "nodes": [{"id": "a", "type": "trigger", "event": "e", "next": "a"}]}, "loop with no wait"),
            ({"entry": "missing", "nodes": [{"id": "a", "type": "exit"}]}, "not defined"),
            ({"entry": "a", "nodes": [{"id": "a", "type": "exit"}]}, "must be a 'trigger'"),
            ({"entry": "a", "nodes": [{"id": "a", "type": "trigger", "next": "b"}, {"id": "b", "type": "exit"}]}, "needs an 'event'"),
            ({"entry": "a", "nodes": [{"id": "a", "type": "trigger", "event": "e", "next": "b"}, {"id": "b", "type": "send", "channel": "smoke-signal", "body": "x", "next": "c"}, {"id": "c", "type": "exit"}]}, "invalid channel"),
            ({"entry": "a", "nodes": [{"id": "a", "type": "trigger", "event": "e", "next": "b"}, {"id": "b", "type": "send", "channel": "email", "next": "c"}, {"id": "c", "type": "exit"}]}, "needs a 'body'"),
            ({"entry": "a", "nodes": [{"id": "a", "type": "trigger", "event": "e", "next": "b"}, {"id": "b", "type": "wait", "next": "c"}, {"id": "c", "type": "exit"}]}, "positive duration"),
            ({"entry": "a", "nodes": [{"id": "a", "type": "trigger", "event": "e", "next": "b"}, {"id": "b", "type": "branch", "conditions": [{"if": {"type": "attribute", "field": "x", "operator": "exists"}, "next": "c"}], "next": "c"}, {"id": "c", "type": "exit"}]}, "needs a 'default'"),
        ],
    )
    def test_broken_definitions_are_rejected(self, definition, expected):
        with pytest.raises(ValidationFailed, match=expected):
            journey_def.validate(definition)

    def test_a_loop_containing_a_wait_is_allowed(self):
        looping = {
            "entry": "a",
            "nodes": [
                {"id": "a", "type": "trigger", "event": "e", "next": "w"},
                {"id": "w", "type": "wait", "duration_hours": 24, "next": "s"},
                {"id": "s", "type": "send", "channel": "email", "body": "nudge", "next": "w"},
            ],
        }
        assert journey_def.validate(looping)

    def test_publishing_validates(self, session, admin):
        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        assert engine.publish(session, admin, journey.id).status == "published"

    def test_cannot_enrol_into_an_unpublished_journey(self, session, admin, contact):
        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        with pytest.raises(ValidationFailed, match="not published"):
            engine.enrol(session, admin, journey.id, contact)


class TestFRC2:
    """FR-C2 — the journey fires on its defined trigger."""

    def test_matching_event_enrols(self, session, admin, contact):
        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        engine.publish(session, admin, journey.id)

        runs = engine.handle_event(session, admin, "cart_abandoned", contact)
        assert len(runs) == 1

    def test_unrelated_event_does_not_enrol(self, session, admin, contact):
        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        engine.publish(session, admin, journey.id)

        assert engine.handle_event(session, admin, "newsletter_open", contact) == []

    def test_a_contact_enrols_only_once(self, session, admin, contact):
        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        engine.publish(session, admin, journey.id)

        engine.handle_event(session, admin, "cart_abandoned", contact)
        second = engine.handle_event(session, admin, "cart_abandoned", contact)

        assert second == [], "re-entry would double-send"


class TestFRC3:
    """FR-C3 — one journey sends across email, SMS and WhatsApp."""

    def test_gold_contact_takes_the_whatsapp_branch(self, session, admin, contact, outbox):
        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        engine.publish(session, admin, journey.id)
        engine.handle_event(session, admin, "cart_abandoned", contact)

        channels = [m.channel for m in outbox]
        assert channels == ["email", "whatsapp"]
        assert outbox[0].subject == "Hi Gita"

        run = engine.runs_for(session, admin.org_id, journey.id)[0]
        assert run.status == "completed"

    def test_non_gold_contact_takes_the_sms_default(self, session, admin, outbox):
        result = ingest(
            session,
            admin,
            [
                IngestRecord(
                    identifiers={"email": "basic@example.com", "phone": "9876500041"},
                    attributes={"first_name": "Basic", "tier": "silver"},
                )
            ],
        )
        profile_id = result.profile_ids[0]
        for channel in ("email", "sms", "whatsapp"):
            store.set_consent(session, admin, profile_id, channel, "granted")

        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        engine.publish(session, admin, journey.id)
        engine.handle_event(session, admin, "cart_abandoned", profile_id)

        assert [m.channel for m in outbox] == ["email", "sms"]


class TestWaits:
    def test_a_run_pauses_at_a_wait(self, session, admin, contact, outbox):
        definition = {
            "entry": "a",
            "nodes": [
                {"id": "a", "type": "trigger", "event": "signup", "next": "w"},
                {"id": "w", "type": "wait", "duration_hours": 24, "next": "s"},
                {"id": "s", "type": "send", "channel": "email", "body": "Welcome", "next": "x"},
                {"id": "x", "type": "exit"},
            ],
        }
        journey = engine.create(session, admin, "j", definition)
        engine.publish(session, admin, journey.id)
        engine.handle_event(session, admin, "signup", contact)

        run = engine.runs_for(session, admin.org_id, journey.id)[0]
        assert run.status == "running"
        assert run.wait_until is not None
        assert outbox == [], "nothing should send until the wait elapses"

        # Tick before it is due: still nothing.
        engine.tick(session, admin)
        assert outbox == []

        # Simulate the wait elapsing.
        run.wait_until = utcnow() - timedelta(minutes=1)
        session.flush()
        engine.tick(session, admin)

        assert [m.body for m in outbox] == ["Welcome"]
        assert run.status == "completed"


class TestConsentInJourneys:
    """A journey must not become a way around the consent gate."""

    def test_a_step_is_blocked_without_consent(self, session, admin, outbox):
        result = ingest(
            session,
            admin,
            [IngestRecord(identifiers={"email": "quiet@example.com", "phone": "9876500042"})],
        )
        profile_id = result.profile_ids[0]

        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        engine.publish(session, admin, journey.id)
        engine.handle_event(session, admin, "cart_abandoned", profile_id)

        assert outbox == []
        run = engine.runs_for(session, admin.org_id, journey.id)[0]
        # The run still completes; each step records that it was suppressed.
        assert run.status == "completed"
        assert {h["outcome"] for h in run.history if h["node"] in ("mail", "sms")} == {"suppressed"}


class TestIdempotentSteps:
    def test_re_advancing_does_not_resend(self, session, admin, contact, outbox):
        journey = engine.create(session, admin, "j", CROSS_CHANNEL)
        engine.publish(session, admin, journey.id)
        engine.handle_event(session, admin, "cart_abandoned", contact)
        sent_first_pass = len(outbox)

        run = engine.runs_for(session, admin.org_id, journey.id)[0]
        run.status = "running"
        run.current_node = "mail"
        session.flush()
        engine.advance(session, admin, run)

        assert len(outbox) == sent_first_pass, "step keys must dedupe the resend"

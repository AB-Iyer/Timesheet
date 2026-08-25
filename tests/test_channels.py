"""Module D acceptance criteria (FR-D1, FR-D2, FR-D3, FR-D6, FR-D7, NFR-7)."""

from __future__ import annotations

import pytest

from packages.schema.models import ChannelConfig
from packages.shared.errors import ProviderError
from packages.shared.ids import new_id
from services.cdp.ingest import IngestRecord, ingest
from services.channels import dispatch, registry, rendering
from services.channels.base import OutboundMessage, ProviderResult
from services.consent import store, suppression


@pytest.fixture
def contact(session, admin):
    result = ingest(
        session,
        admin,
        [
            IngestRecord(
                identifiers={"email": "meera@example.com", "phone": "9876500030"},
                attributes={"first_name": "Meera", "city": "Chennai"},
            )
        ],
    )
    profile_id = result.profile_ids[0]
    for channel in ("email", "sms", "whatsapp"):
        store.set_consent(session, admin, profile_id, channel, "granted")
    return profile_id


class TestFRD1toD3:
    """Sends happen on each channel and are tracked."""

    @pytest.mark.parametrize("channel,recipient", [
        ("email", "meera@example.com"),
        ("sms", "+919876500030"),
        ("whatsapp", "+919876500030"),
    ])
    def test_send_reaches_the_right_address(self, session, admin, contact, channel, recipient):
        message = dispatch.send(
            session, admin, profile_id=contact, channel=channel, body="Hello", subject="Hi"
        )

        assert message.status == "sent"
        assert message.recipient == recipient
        assert message.provider == "console"

    def test_opens_and_clicks_are_recorded(self, session, admin, contact):
        message = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="Hi"
        )

        dispatch.record_engagement(session, admin.org_id, message.id, "open")
        assert message.opened_at is not None

        dispatch.record_engagement(session, admin.org_id, message.id, "click")
        assert message.clicked_at is not None

    def test_a_click_implies_an_open(self, session, admin, contact):
        message = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="Hi"
        )
        dispatch.record_engagement(session, admin.org_id, message.id, "click")

        # Pixel blocking is common; a click still proves the message was seen.
        assert message.opened_at is not None


class TestPersonalisation:
    """Rendering is applied before the message leaves (FR-D1, base for FR-E1)."""

    def test_placeholders_resolve(self, session, admin, contact, outbox):
        dispatch.send(
            session,
            admin,
            profile_id=contact,
            channel="email",
            subject="Hi {{ first_name }}",
            body="We ship to {{ city }}.",
        )

        assert outbox[-1].subject == "Hi Meera"
        assert outbox[-1].body == "We ship to Chennai."

    def test_fallback_is_used_for_missing_data(self):
        assert rendering.render("Hi {{ nickname | there }}", {}) == "Hi there"

    def test_unknown_placeholder_renders_empty_not_raw(self):
        # A customer must never see "{{ first_name }}" in a message.
        assert rendering.render("Hi {{ nope }}!", {}) == "Hi !"

    def test_nested_trait_lookup(self):
        context = {"traits": {"purchase_count": 3}}
        assert rendering.render("You bought {{ traits.purchase_count }}x", context) == "You bought 3x"


class TestNFR7:
    """NFR-7 — idempotent sends; no duplicate delivery on retry."""

    def test_same_key_sends_once(self, session, admin, contact, outbox):
        for _ in range(3):
            dispatch.send(
                session,
                admin,
                profile_id=contact,
                channel="email",
                body="Hello",
                subject="Hi",
                idempotency_key="promo-42",
            )

        assert len(outbox) == 1

    def test_retry_returns_the_original_message(self, session, admin, contact):
        first = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="s",
            idempotency_key="k1",
        )
        second = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="s",
            idempotency_key="k1",
        )

        assert first.id == second.id

    def test_derived_key_deduplicates_identical_content(self, session, admin, contact, outbox):
        for _ in range(2):
            dispatch.send(session, admin, profile_id=contact, channel="email", body="Same", subject="s")

        assert len(outbox) == 1

    def test_different_content_is_a_different_send(self, session, admin, contact, outbox):
        dispatch.send(session, admin, profile_id=contact, channel="email", body="One", subject="s")
        dispatch.send(session, admin, profile_id=contact, channel="email", body="Two", subject="s")

        assert len(outbox) == 2

    def test_a_blocked_send_can_be_retried_after_consent(self, session, admin, outbox):
        result = ingest(session, admin, [IngestRecord(identifiers={"email": "later@x.com"})])
        profile_id = result.profile_ids[0]

        blocked = dispatch.send(
            session, admin, profile_id=profile_id, channel="email", body="Hi", subject="s"
        )
        assert blocked.status == "suppressed"

        store.set_consent(session, admin, profile_id, "email", "granted")
        allowed = dispatch.send(
            session, admin, profile_id=profile_id, channel="email", body="Hi", subject="s"
        )

        assert allowed.status == "sent"
        assert len(outbox) == 1


class TestFRD6:
    """FR-D6 — switching provider requires no journey rebuild."""

    def test_failover_to_the_next_provider(self, session, admin, org, contact):
        class FlakyAdapter:
            name = "flaky"
            channel = "email"

            def __init__(self):
                self.attempts = 0

            def send(self, message: OutboundMessage, config: dict) -> ProviderResult:
                self.attempts += 1
                raise ProviderError("upstream down")

        flaky = FlakyAdapter()
        registry.register(flaky)

        for provider, priority in (("flaky", 10), ("console", 20)):
            session.add(
                ChannelConfig(
                    id=new_id("chn"),
                    org_id=org.id,
                    channel="email",
                    provider=provider,
                    config={},
                    priority=priority,
                )
            )
        session.flush()

        message = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="s"
        )

        assert flaky.attempts == 1
        assert message.status == "sent"
        assert message.provider == "console", "should have fallen through to the backup"

    def test_permanent_rejection_stops_the_chain(self, session, admin, org, contact):
        session.add(
            ChannelConfig(
                id=new_id("chn"),
                org_id=org.id,
                channel="email",
                provider="console",
                config={"fail_permanently": True, "failure_message": "bad address"},
                priority=10,
            )
        )
        session.flush()

        message = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="s"
        )

        assert message.status == "failed"
        assert "bad address" in (message.error or "")
        # FR-D7: a permanent rejection protects future sends too.
        assert suppression.is_suppressed(session, org.id, "email", "meera@example.com")

    def test_transient_failure_stays_queued_for_retry(self, session, admin, org, contact):
        config_row = ChannelConfig(
            id=new_id("chn"),
            org_id=org.id,
            channel="email",
            provider="console",
            config={"fail": True},
            priority=10,
        )
        session.add(config_row)
        session.flush()

        message = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="s",
            idempotency_key="retry-me",
        )
        assert message.status == "queued"

        # Provider recovers; the same key resumes rather than duplicating.
        config_row.config = {}
        session.flush()
        retried = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="s",
            idempotency_key="retry-me",
        )

        assert retried.id == message.id
        assert retried.status == "sent"


class TestFRD7:
    """FR-D7 — bounces suppressed; reputation protected."""

    def test_bounce_receipt_suppresses_the_address(self, session, admin, org, contact):
        message = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="s"
        )

        dispatch.record_receipt(
            session, org.id, message_id=message.id, status="bounced", detail="no mailbox"
        )

        assert message.status == "bounced"
        assert suppression.is_suppressed(session, org.id, "email", "meera@example.com")

    def test_delivery_receipt_marks_delivered(self, session, admin, org, contact):
        message = dispatch.send(
            session, admin, profile_id=contact, channel="email", body="Hi", subject="s"
        )
        dispatch.record_receipt(
            session, org.id, provider_message_id=message.provider_message_id, status="delivered"
        )

        assert message.status == "delivered"
        assert message.delivered_at is not None


class TestBulkSend:
    def test_counts_outcomes_per_status(self, session, admin, contact):
        result = ingest(session, admin, [IngestRecord(identifiers={"email": "noconsent@x.com"})])
        no_consent = result.profile_ids[0]

        outcome = dispatch.send_to_segment(
            session,
            admin,
            profile_ids=[contact, no_consent],
            channel="email",
            body="Sale",
            subject="Sale",
        )

        assert outcome["counts"]["sent"] == 1
        assert outcome["counts"]["suppressed"] == 1

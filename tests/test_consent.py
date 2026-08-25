"""FR-A6 and the Section 00 constraint: consent is enforced at send time."""

from __future__ import annotations

import pytest

from packages.shared.errors import (
    ConsentDenied,
    FrequencyCapExceeded,
    SuppressedRecipient,
)
from services.cdp.ingest import IngestRecord, ingest
from services.channels import dispatch
from services.consent import gate, store, suppression


@pytest.fixture
def profile_id(session, admin):
    result = ingest(
        session,
        admin,
        [
            IngestRecord(
                identifiers={"email": "meera@example.com", "phone": "9876500010"},
                attributes={"first_name": "Meera"},
            )
        ],
    )
    return result.profile_ids[0]


class TestConsentStore:
    """FR-A6 — every contact has consent state, per channel."""

    def test_latest_record_wins(self, session, admin, profile_id):
        store.set_consent(session, admin, profile_id, "email", "granted")
        store.set_consent(session, admin, profile_id, "email", "withdrawn")

        assert store.current_status(session, admin.org_id, profile_id, "email") == "withdrawn"

    def test_consent_is_per_channel(self, session, admin, profile_id):
        store.set_consent(session, admin, profile_id, "email", "granted")

        assert store.current_status(session, admin.org_id, profile_id, "email") == "granted"
        assert store.current_status(session, admin.org_id, profile_id, "whatsapp") is None

    def test_consent_is_per_purpose(self, session, admin, profile_id):
        store.set_consent(session, admin, profile_id, "email", "granted", purpose="marketing")
        store.set_consent(
            session, admin, profile_id, "email", "withdrawn", purpose="transactional"
        )

        assert (
            store.current_status(session, admin.org_id, profile_id, "email", "marketing")
            == "granted"
        )
        assert (
            store.current_status(session, admin.org_id, profile_id, "email", "transactional")
            == "withdrawn"
        )

    def test_history_is_append_only(self, session, admin, profile_id):
        store.set_consent(session, admin, profile_id, "email", "granted")
        store.set_consent(session, admin, profile_id, "email", "withdrawn")

        # Both rows survive — the evidence trail a DPDP audit needs (NFR-5).
        assert len(store.history(session, admin.org_id, profile_id)) == 2

    def test_invalid_status_rejected(self, session, admin, profile_id):
        from packages.shared.errors import ValidationFailed

        with pytest.raises(ValidationFailed):
            store.set_consent(session, admin, profile_id, "email", "maybe")


class TestGate:
    """The enforcement point itself."""

    def test_no_record_means_no_send(self, session, admin, profile_id):
        with pytest.raises(ConsentDenied):
            gate.clear_to_send(session, admin.org_id, profile_id, "email")

    def test_withdrawn_blocks(self, session, admin, profile_id):
        store.set_consent(session, admin, profile_id, "email", "granted")
        store.set_consent(session, admin, profile_id, "email", "withdrawn")

        with pytest.raises(ConsentDenied):
            gate.clear_to_send(session, admin.org_id, profile_id, "email")

    def test_granted_clears(self, session, admin, profile_id):
        store.set_consent(session, admin, profile_id, "email", "granted")
        clearance = gate.clear_to_send(session, admin.org_id, profile_id, "email")

        assert clearance.recipient == "meera@example.com"
        assert clearance.consent_id

    def test_missing_channel_identity_blocks(self, session, admin):
        result = ingest(session, admin, [IngestRecord(identifiers={"email": "only@x.com"})])
        only_email = result.profile_ids[0]
        store.set_consent(session, admin, only_email, "sms", "granted")

        # Consent for SMS is meaningless with no phone number on file.
        with pytest.raises(ConsentDenied):
            gate.clear_to_send(session, admin.org_id, only_email, "sms")

    def test_suppression_beats_consent(self, session, admin, profile_id):
        store.set_consent(session, admin, profile_id, "email", "granted")
        suppression.suppress(session, admin.org_id, "email", "meera@example.com", "hard_bounce")

        with pytest.raises(SuppressedRecipient):
            gate.clear_to_send(session, admin.org_id, profile_id, "email")

    def test_frequency_cap(self, session, admin, org, profile_id):
        org.settings = {"frequency_cap_per_day": 2}
        session.flush()
        store.set_consent(session, admin, profile_id, "email", "granted")

        for index in range(2):
            dispatch.send(
                session, admin, profile_id=profile_id, channel="email", body=f"m{index}", subject="s"
            )

        with pytest.raises(FrequencyCapExceeded):
            gate.clear_to_send(session, admin.org_id, profile_id, "email")

    def test_blocked_messages_do_not_consume_the_cap(self, session, admin, org, profile_id):
        org.settings = {"frequency_cap_per_day": 2}
        session.flush()

        # Two blocked attempts (no consent yet)...
        for index in range(2):
            dispatch.send(
                session, admin, profile_id=profile_id, channel="email", body=f"x{index}", subject="s"
            )
        store.set_consent(session, admin, profile_id, "email", "granted")

        # ...must leave the budget intact.
        clearance = gate.clear_to_send(session, admin.org_id, profile_id, "email")
        assert clearance.recipient == "meera@example.com"

    def test_explain_does_not_raise(self, session, admin, profile_id):
        verdict = gate.explain(session, admin.org_id, profile_id, "email")

        assert verdict["allowed"] is False
        assert verdict["reason"] == "consent_denied"


class TestClearanceCannotBeForged:
    """Section 13: no channel adapter may bypass the consent gate."""

    def test_direct_construction_is_refused(self, org):
        with pytest.raises(RuntimeError, match="only be issued by"):
            gate.SendClearance(
                org_id=org.id,
                profile_id="prof_x",
                channel="email",
                purpose="marketing",
                recipient="attacker@example.com",
                consent_id="fake",
            )

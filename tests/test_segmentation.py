"""Module B acceptance criteria (FR-B1, FR-B4)."""

from __future__ import annotations

import pytest

from packages.shared.errors import ValidationFailed
from services.cdp import profiles
from services.cdp.ingest import IngestRecord, ingest
from services.consent import store, suppression
from services.segmentation import rules
from services.segmentation import service as segments


@pytest.fixture
def population(session, admin):
    """Four contacts with deliberately different shapes."""
    people = [
        ("meera@x.com", "9876500021", "Chennai", 250000, True),
        ("rohan@x.com", "9876500022", "Mumbai", 50000, True),
        ("anjali@x.com", "9876500023", "Chennai", 900000, False),
        ("vikram@x.com", "9876500024", "Chennai", None, True),
    ]
    ids = {}
    for email, phone, city, spend, consented in people:
        record = IngestRecord(
            identifiers={"email": email, "phone": phone},
            attributes={"city": city, "first_name": email[0].upper()},
            event_name="purchase" if spend else None,
            event_properties={"value_minor": spend} if spend else {},
        )
        result = ingest(session, admin, [record])
        profile_id = result.profile_ids[0]
        profiles.recompute_traits(session, admin.org_id, profile_id)
        store.set_consent(
            session, admin, profile_id, "email", "granted" if consented else "withdrawn"
        )
        ids[email] = profile_id
    return ids


def _count(session, org_id, node) -> int:
    return segments.preview(session, org_id, {"include": node})["count"]


class TestFRB1:
    """FR-B1 — segment built without code; count preview shown."""

    def test_attribute_equality(self, session, admin, population):
        node = {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"}
        assert _count(session, admin.org_id, node) == 3

    def test_and_group(self, session, admin, population):
        node = {
            "op": "and",
            "conditions": [
                {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"},
                {"type": "event", "name": "purchase", "operator": "performed"},
            ],
        }
        assert _count(session, admin.org_id, node) == 2

    def test_or_group(self, session, admin, population):
        node = {
            "op": "or",
            "conditions": [
                {"type": "attribute", "field": "city", "operator": "eq", "value": "Mumbai"},
                {"type": "trait", "field": "lifetime_value_minor", "operator": "gte", "value": 900000},
            ],
        }
        assert _count(session, admin.org_id, node) == 2

    def test_not_group(self, session, admin, population):
        node = {
            "op": "not",
            "conditions": [
                {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"}
            ],
        }
        assert _count(session, admin.org_id, node) == 1

    def test_numeric_comparison_is_not_lexical(self, session, admin, population):
        # The bug this guards: "50000" > "250000" as strings.
        node = {"type": "trait", "field": "lifetime_value_minor", "operator": "gt", "value": 100000}
        assert _count(session, admin.org_id, node) == 2

    def test_event_not_performed(self, session, admin, population):
        node = {"type": "event", "name": "purchase", "operator": "not_performed"}
        assert _count(session, admin.org_id, node) == 1

    def test_event_within_window(self, session, admin, population):
        recent = {"type": "event", "name": "purchase", "operator": "performed", "within_days": 30}
        assert _count(session, admin.org_id, recent) == 3

    def test_event_count_threshold(self, session, admin, population):
        ingest(
            session,
            admin,
            [
                IngestRecord(
                    identifiers={"email": "meera@x.com"},
                    event_name="purchase",
                    event_properties={"value_minor": 1000},
                )
            ],
        )
        node = {"type": "event", "name": "purchase", "operator": "performed", "count_gte": 2}
        assert _count(session, admin.org_id, node) == 1

    def test_consent_condition_uses_latest_status(self, session, admin, population):
        node = {"type": "consent", "channel": "email", "status": "granted"}
        assert _count(session, admin.org_id, node) == 3

    def test_exists_operator(self, session, admin, population):
        assert _count(session, admin.org_id, {"type": "attribute", "field": "city", "operator": "exists"}) == 4
        assert _count(session, admin.org_id, {"type": "attribute", "field": "nope", "operator": "not_exists"}) == 4

    def test_in_operator(self, session, admin, population):
        node = {
            "type": "attribute",
            "field": "city",
            "operator": "in",
            "value": ["Mumbai", "Delhi"],
        }
        assert _count(session, admin.org_id, node) == 1

    def test_preview_returns_a_readable_description(self, session, admin, population):
        node = {
            "op": "and",
            "conditions": [
                {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"},
                {"type": "event", "name": "purchase", "operator": "performed", "within_days": 30},
            ],
        }
        result = segments.preview(session, admin.org_id, {"include": node})

        assert "city eq 'Chennai'" in result["description"]
        assert "last 30 days" in result["description"]
        assert len(result["sample"]) == result["count"]

    def test_merged_profiles_are_excluded(self, session, admin, population):
        before = _count(session, admin.org_id, {"type": "attribute", "field": "city", "operator": "exists"})
        # Merge two existing contacts by asserting a shared identity.
        ingest(
            session,
            admin,
            [IngestRecord(identifiers={"email": "meera@x.com", "phone": "9876500022"})],
        )
        after = _count(session, admin.org_id, {"type": "attribute", "field": "city", "operator": "exists"})

        assert after == before - 1


class TestFRB4:
    """FR-B4 — excluded contacts never receive the send."""

    def test_exclude_suppressed(self, session, admin, population):
        suppression.suppress(session, admin.org_id, "email", "meera@x.com", "hard_bounce")
        definition = {
            "include": {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"},
            "exclude_suppressed_on": "email",
        }
        assert segments.preview(session, admin.org_id, definition)["count"] == 2

    def test_exclude_another_segment(self, session, admin, population):
        vips = segments.create(
            session,
            admin,
            "VIPs",
            {"include": {"type": "trait", "field": "lifetime_value_minor", "operator": "gte", "value": 900000}},
        )
        segments.materialise(session, admin, vips.id)

        definition = {
            "include": {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"},
            "exclude_segment_ids": [vips.id],
        }
        assert segments.preview(session, admin.org_id, definition)["count"] == 2


class TestValidation:
    """A definition that cannot compile must be rejected, not silently wrong."""

    @pytest.mark.parametrize(
        "node",
        [
            {"type": "attribute", "operator": "eq", "value": 1},          # no field
            {"type": "attribute", "field": "x", "operator": "spaceship", "value": 1},
            {"type": "event", "operator": "performed"},                   # no name
            {"type": "unknown", "field": "x"},
            {"op": "and", "conditions": []},
            {"op": "xor", "conditions": [{"type": "attribute", "field": "a", "operator": "exists"}]},
            {"type": "event", "name": "x", "operator": "performed", "within_days": -5},
            {"type": "consent"},                                          # no channel
        ],
    )
    def test_invalid_rules_rejected(self, node):
        with pytest.raises(ValidationFailed):
            rules.validate({"include": node})

    def test_nesting_depth_is_bounded(self):
        node = {"type": "attribute", "field": "a", "operator": "exists"}
        for _ in range(rules.MAX_DEPTH + 2):
            node = {"op": "and", "conditions": [node]}

        with pytest.raises(ValidationFailed, match="nesting"):
            rules.validate({"include": node})


class TestLifecycle:
    def test_materialise_snapshots_membership(self, session, admin, population):
        segment = segments.create(
            session,
            admin,
            "Chennai",
            {"include": {"type": "attribute", "field": "city", "operator": "eq", "value": "Chennai"}},
        )
        assert segments.materialise(session, admin, segment.id) == 3
        assert segment.last_count == 3

    def test_human_segments_start_active(self, session, admin):
        segment = segments.create(
            session,
            admin,
            "All",
            {"include": {"type": "attribute", "field": "city", "operator": "exists"}},
        )
        assert segment.status == "active"

    def test_agent_segments_must_start_as_drafts(self, session, admin):
        with pytest.raises(ValidationFailed):
            segments.create(
                session,
                admin,
                "Agent",
                {"include": {"type": "attribute", "field": "city", "operator": "exists"}},
                origin="agent",
                status="active",
            )

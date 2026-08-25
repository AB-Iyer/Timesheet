"""Module A acceptance criteria (Section 08)."""

from __future__ import annotations

import pytest

from packages.shared.errors import ValidationFailed
from services.cdp import identity, profiles
from services.cdp.ingest import IngestRecord, ingest, records_from_csv


def _ingest_one(session, principal, **kwargs):
    return ingest(session, principal, [IngestRecord(**kwargs)])


class TestFRA1:
    """FR-A1 — a source connects and data appears in profiles."""

    def test_api_ingest_creates_profile_and_event(self, session, admin):
        result = _ingest_one(
            session,
            admin,
            identifiers={"email": "meera@example.com"},
            attributes={"city": "Chennai"},
            event_name="page_view",
        )

        assert result.profiles_created == 1
        assert result.events_written == 1

        view = profiles.unified_view(session, admin.org_id, result.profile_ids[0])
        assert view["attributes"]["city"] == "Chennai"
        assert [e["name"] for e in view["recent_events"]] == ["page_view"]

    def test_csv_import(self, session, admin):
        csv_content = "email,first_name,city\na@x.com,Asha,Pune\nb@x.com,Bala,Kochi\n"
        records = records_from_csv(csv_content)
        result = ingest(session, admin, records, source="csv")

        assert result.profiles_created == 2
        assert result.errors == []

    def test_one_bad_row_does_not_reject_the_batch(self, session, admin):
        records = [
            IngestRecord(identifiers={"email": "good@x.com"}),
            IngestRecord(identifiers={"email": "not-an-email"}),
            IngestRecord(identifiers={"email": "alsogood@x.com"}),
        ]
        result = ingest(session, admin, records)

        assert result.profiles_created == 2
        assert len(result.errors) == 1
        assert "record 1" in result.errors[0]


class TestFRA2:
    """FR-A2 — connectors map onto the unified schema."""

    @pytest.mark.parametrize(
        "connector,row,expected_identifier",
        [
            ("ecommerce", "customer_email,first_name\nz@shop.in,Zoya\n", "z@shop.in"),
            ("crm", "Email,FirstName\nlead@corp.com,Lead\n", "lead@corp.com"),
            ("whatsapp", "wa_id,profile_name\n919876500001,Wanda\n", "+919876500001"),
        ],
    )
    def test_connector_mapping(self, session, admin, connector, row, expected_identifier):
        records = records_from_csv(row, connector=connector)
        result = ingest(session, admin, records, source=connector)

        assert result.profiles_created == 1
        view = profiles.unified_view(session, admin.org_id, result.profile_ids[0])
        assert expected_identifier in [i["value"] for i in view["identities"]]

    def test_unknown_connector_is_rejected(self):
        with pytest.raises(ValidationFailed):
            records_from_csv("a,b\n1,2\n", connector="nope")


class TestFRA3:
    """FR-A3 — duplicate records merge into one profile."""

    def test_shared_identifier_merges_two_profiles(self, session, admin):
        first = _ingest_one(session, admin, identifiers={"email": "m@x.com"}, attributes={"a": 1})
        second = _ingest_one(session, admin, identifiers={"phone": "9876500002"}, attributes={"b": 2})
        assert first.profile_ids[0] != second.profile_ids[0]

        merged = _ingest_one(
            session, admin, identifiers={"email": "m@x.com", "phone": "9876500002"}
        )

        assert merged.profiles_merged == 1
        survivor = merged.profile_ids[0]
        assert survivor == first.profile_ids[0], "the older profile should survive"

        view = profiles.unified_view(session, admin.org_id, survivor)
        assert view["attributes"] == {"a": 1, "b": 2}
        assert {i["value"] for i in view["identities"]} == {"m@x.com", "+919876500002"}

    def test_merged_profile_id_still_resolves(self, session, admin):
        first = _ingest_one(session, admin, identifiers={"email": "m@x.com"})
        second = _ingest_one(session, admin, identifiers={"phone": "9876500003"})
        _ingest_one(session, admin, identifiers={"email": "m@x.com", "phone": "9876500003"})

        # A caller holding the losing id must still land on the survivor.
        resolved = profiles.get_profile(session, admin.org_id, second.profile_ids[0])
        assert resolved.id == first.profile_ids[0]

    def test_events_follow_the_merge(self, session, admin):
        a = _ingest_one(session, admin, identifiers={"email": "m@x.com"}, event_name="signup")
        _ingest_one(session, admin, identifiers={"phone": "9876500004"}, event_name="purchase")
        _ingest_one(session, admin, identifiers={"email": "m@x.com", "phone": "9876500004"})

        view = profiles.unified_view(session, admin.org_id, a.profile_ids[0])
        assert {e["name"] for e in view["recent_events"]} == {"signup", "purchase"}

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("Meera@Example.COM", "meera@example.com"),
            ("  spaced@x.com ", "spaced@x.com"),
        ],
    )
    def test_email_normalisation(self, raw, expected):
        assert identity.normalise("email", raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("98765 43210", "+919876543210"),
            ("+91 98765-43210", "+919876543210"),
            ("098765 43210", "+919876543210"),
            ("00919876543210", "+919876543210"),
        ],
    )
    def test_phone_normalisation_is_india_first(self, raw, expected):
        assert identity.normalise("phone", raw) == expected

    def test_invalid_identifiers_are_rejected(self):
        for bad_type, bad_value in [("email", "no-at-sign"), ("phone", "abc"), ("email", "")]:
            with pytest.raises(ValidationFailed):
                identity.normalise(bad_type, bad_value)


class TestFRA4:
    """FR-A4 — the profile reflects a new event in near-real-time."""

    def test_event_is_visible_immediately(self, session, admin):
        result = _ingest_one(session, admin, identifiers={"email": "m@x.com"})
        profile_id = result.profile_ids[0]

        _ingest_one(
            session,
            admin,
            identifiers={"email": "m@x.com"},
            event_name="add_to_cart",
            event_properties={"sku": "A1"},
        )

        view = profiles.unified_view(session, admin.org_id, profile_id)
        assert view["recent_events"][0]["name"] == "add_to_cart"
        assert view["recent_events"][0]["properties"]["sku"] == "A1"


class TestFRA7:
    """FR-A7 — traits recalculate on new data and are usable in segments."""

    def test_traits_derive_from_events(self, session, admin):
        result = _ingest_one(
            session,
            admin,
            identifiers={"email": "m@x.com"},
            event_name="purchase",
            event_properties={"value_minor": 150000},
        )
        profile_id = result.profile_ids[0]
        _ingest_one(
            session,
            admin,
            identifiers={"email": "m@x.com"},
            event_name="purchase",
            event_properties={"value_minor": 50000},
        )

        traits = profiles.recompute_traits(session, admin.org_id, profile_id)
        assert traits["purchase_count"] == 2
        assert traits["lifetime_value_minor"] == 200000
        assert traits["event_count"] == 2


class TestDR1:
    """DR-1 — custom attributes extend the schema without breaking core."""

    def test_arbitrary_attributes_round_trip(self, session, admin):
        result = _ingest_one(
            session,
            admin,
            identifiers={"email": "m@x.com"},
            attributes={"loyalty_tier": "platinum", "store_id": 42, "opted_in_sms": True},
        )
        view = profiles.unified_view(session, admin.org_id, result.profile_ids[0])

        assert view["attributes"]["loyalty_tier"] == "platinum"
        assert view["attributes"]["store_id"] == 42
        assert view["attributes"]["opted_in_sms"] is True


class TestTenancy:
    """Cross-tenant isolation underpins every other guarantee."""

    def test_profiles_are_not_visible_across_orgs(self, session, admin):
        from packages.schema.bootstrap import create_org
        from packages.shared.auth import Principal
        from packages.shared.errors import NotFound

        result = _ingest_one(session, admin, identifiers={"email": "m@x.com"})
        other_org = create_org(session, "Rival Retail")
        intruder = Principal(org_id=other_org.id, actor_id="x", role="admin")

        with pytest.raises(NotFound):
            profiles.get_profile(session, intruder.org_id, result.profile_ids[0])

"""Module H acceptance criteria (FR-H1, FR-H4)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from packages.shared.db import utcnow
from services.analytics import queries
from services.campaigns import service as campaigns
from services.cdp.ingest import IngestRecord, ingest
from services.channels import dispatch
from services.consent import store


@pytest.fixture
def audience(session, admin):
    ids = []
    for index in range(4):
        result = ingest(
            session,
            admin,
            [IngestRecord(identifiers={"email": f"u{index}@x.com"}, attributes={"n": index})],
        )
        ids.append(result.profile_ids[0])
    # The fourth contact never consents, so it exercises the suppressed path.
    for profile_id in ids[:3]:
        store.set_consent(session, admin, profile_id, "email", "granted")
    return ids


@pytest.fixture
def campaign(session, admin):
    return campaigns.create(session, admin, "Diwali sale")


class TestFRH1:
    """FR-H1 — sends, opens, clicks, conversions visible per campaign/channel."""

    def test_counts_by_status(self, session, admin, audience, campaign):
        for profile_id in audience:
            dispatch.send(
                session, admin, profile_id=profile_id, channel="email",
                subject="Diwali", body="50% off", campaign_id=campaign.id,
            )

        report = queries.campaign_performance(session, admin.org_id, campaign.id)

        assert report["messages"]["sent"] == 3
        assert report["messages"]["suppressed"] == 1
        assert report["messages"]["total"] == 4

    def test_engagement_rates_exclude_suppressed(self, session, admin, audience, campaign):
        messages = [
            dispatch.send(
                session, admin, profile_id=profile_id, channel="email",
                subject="Diwali", body="50% off", campaign_id=campaign.id,
            )
            for profile_id in audience
        ]
        dispatch.record_engagement(session, admin.org_id, messages[0].id, "open")
        dispatch.record_engagement(session, admin.org_id, messages[1].id, "click")

        report = queries.campaign_performance(session, admin.org_id, campaign.id)

        # 2 engaged of 3 delivered — a consent block must not dilute the rate.
        assert report["engagement"]["opens"] == 2
        assert report["engagement"]["clicks"] == 1
        assert report["engagement"]["open_rate"] == pytest.approx(2 / 3, abs=1e-4)

    def test_channel_breakdown(self, session, admin, audience, campaign):
        for profile_id in audience[:2]:
            store.set_consent(session, admin, profile_id, "sms", "granted")
        ingest(
            session,
            admin,
            [IngestRecord(identifiers={"email": "u0@x.com", "phone": "9876500051"})],
        )

        dispatch.send(
            session, admin, profile_id=audience[0], channel="email",
            subject="s", body="b", campaign_id=campaign.id,
        )
        dispatch.send(
            session, admin, profile_id=audience[0], channel="sms",
            body="b", campaign_id=campaign.id,
        )

        breakdown = {
            row["channel"]: row
            for row in queries.channel_breakdown(session, admin.org_id, campaign.id)
        }
        assert breakdown["email"]["delivered"] == 1
        assert breakdown["sms"]["delivered"] == 1

    def test_overview_totals(self, session, admin, audience, campaign):
        for profile_id in audience:
            dispatch.send(
                session, admin, profile_id=profile_id, channel="email",
                subject="s", body="b", campaign_id=campaign.id,
            )

        overview = queries.overview(session, admin.org_id)

        assert overview["totals"]["campaigns"] == 1
        assert overview["totals"]["messages_delivered"] == 3
        assert overview["totals"]["messages_suppressed"] == 1


class TestFRH4:
    """FR-H4 — attributed revenue shown per campaign."""

    def test_last_touch_attribution(self, session, admin, audience, campaign):
        dispatch.send(
            session, admin, profile_id=audience[0], channel="email",
            subject="s", body="b", campaign_id=campaign.id,
        )

        conversion = queries.record_conversion(session, admin.org_id, audience[0], 450000)

        assert conversion.campaign_id == campaign.id

    def test_the_most_recent_campaign_wins(self, session, admin, audience, campaign):
        later = campaigns.create(session, admin, "Follow-up")
        first = dispatch.send(
            session, admin, profile_id=audience[0], channel="email",
            subject="s", body="first", campaign_id=campaign.id,
        )
        second = dispatch.send(
            session, admin, profile_id=audience[0], channel="email",
            subject="s", body="second", campaign_id=later.id,
        )
        # Make the ordering unambiguous rather than relying on clock resolution.
        first.sent_at = utcnow() - timedelta(hours=2)
        second.sent_at = utcnow() - timedelta(hours=1)
        session.flush()

        conversion = queries.record_conversion(session, admin.org_id, audience[0], 100000)

        assert conversion.campaign_id == later.id

    def test_conversions_outside_the_window_are_unattributed(self, session, admin, audience, campaign):
        message = dispatch.send(
            session, admin, profile_id=audience[0], channel="email",
            subject="s", body="b", campaign_id=campaign.id,
        )
        message.sent_at = utcnow() - timedelta(days=30)
        session.flush()

        conversion = queries.record_conversion(session, admin.org_id, audience[0], 100000)

        assert conversion.campaign_id is None

    def test_a_suppressed_message_earns_no_attribution(self, session, admin, audience, campaign):
        # audience[3] never consented, so nothing reached them.
        dispatch.send(
            session, admin, profile_id=audience[3], channel="email",
            subject="s", body="b", campaign_id=campaign.id,
        )

        conversion = queries.record_conversion(session, admin.org_id, audience[3], 999999)

        assert conversion.campaign_id is None

    def test_revenue_rolls_up_to_the_campaign(self, session, admin, audience, campaign):
        for profile_id in audience[:2]:
            dispatch.send(
                session, admin, profile_id=profile_id, channel="email",
                subject="s", body="b", campaign_id=campaign.id,
            )
            queries.record_conversion(session, admin.org_id, profile_id, 250000)

        report = queries.campaign_performance(session, admin.org_id, campaign.id)

        assert report["revenue"]["conversions"] == 2
        assert report["revenue"]["attributed_revenue_minor"] == 500000
        assert report["revenue"]["currency"] == "INR"

    def test_explicit_campaign_overrides_attribution(self, session, admin, audience, campaign):
        other = campaigns.create(session, admin, "Manual")
        dispatch.send(
            session, admin, profile_id=audience[0], channel="email",
            subject="s", body="b", campaign_id=campaign.id,
        )

        conversion = queries.record_conversion(
            session, admin.org_id, audience[0], 100000, campaign_id=other.id
        )

        assert conversion.campaign_id == other.id

    def test_empty_campaign_reports_zeroes_not_errors(self, session, admin, campaign):
        report = queries.campaign_performance(session, admin.org_id, campaign.id)

        assert report["messages"]["total"] == 0
        assert report["engagement"]["open_rate"] == 0.0
        assert report["revenue"]["attributed_revenue_minor"] == 0

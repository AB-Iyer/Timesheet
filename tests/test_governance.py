"""Module J acceptance criteria (FR-J1, FR-J2, FR-J3)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from packages.schema.models import AuditLog
from packages.shared.auth import ROLE_PERMISSIONS, Principal, agent_principal
from packages.shared.errors import (
    ApprovalRequired,
    PermissionDenied,
    ValidationFailed,
)
from services.campaigns import service as campaigns
from services.cdp.ingest import IngestRecord, ingest
from services.governance import approvals
from services.segmentation import service as segments


class TestFRJ1:
    """FR-J1 — roles restrict features and data appropriately."""

    @pytest.mark.parametrize(
        "role,permission,allowed",
        [
            ("owner", "message:send", True),
            ("admin", "message:send", True),
            ("marketer", "message:send", True),
            ("marketer", "audit:read", False),
            ("analyst", "analytics:read", True),
            ("analyst", "message:send", False),
            ("analyst", "segment:write", False),
            ("service", "event:write", True),
            ("service", "message:send", False),
            ("agent", "segment:write", True),
            ("agent", "message:send", False),
            ("agent", "approval:decide", False),
        ],
    )
    def test_permission_matrix(self, org, role, permission, allowed):
        principal = Principal(org_id=org.id, actor_id="x", role=role)
        assert principal.has(permission) is allowed

    def test_wildcards_widen_within_a_resource(self, org):
        admin = Principal(org_id=org.id, actor_id="x", role="admin")
        assert admin.has("profile:read") and admin.has("profile:write")

    def test_unknown_role_has_nothing(self, org):
        nobody = Principal(org_id=org.id, actor_id="x", role="intern")
        assert nobody.permissions() == set()
        with pytest.raises(PermissionDenied):
            nobody.require("profile:read")

    def test_no_role_can_both_invoke_agents_and_escape_approval(self, org):
        """The invariant behind FR-J3: no agent role may decide approvals."""
        assert "approval:decide" not in ROLE_PERMISSIONS["agent"]
        assert "*" not in ROLE_PERMISSIONS["agent"]

    def test_analyst_cannot_write_segments(self, session, analyst):
        with pytest.raises(PermissionDenied):
            segments.create(
                session,
                analyst,
                "x",
                {"include": {"type": "attribute", "field": "a", "operator": "exists"}},
            )


class TestFRJ2:
    """FR-J2 — every sensitive action is logged and reviewable."""

    def test_ingest_is_audited(self, session, admin):
        ingest(session, admin, [IngestRecord(identifiers={"email": "a@x.com"})])

        entries = session.scalars(
            select(AuditLog).where(AuditLog.action == "cdp.ingest")
        ).all()
        assert len(entries) == 1
        assert entries[0].actor_id == admin.actor_id

    def test_consent_changes_are_audited(self, session, admin):
        from services.consent import store

        result = ingest(session, admin, [IngestRecord(identifiers={"email": "a@x.com"})])
        store.set_consent(session, admin, result.profile_ids[0], "email", "granted")

        entries = session.scalars(
            select(AuditLog).where(AuditLog.action == "consent.set")
        ).all()
        assert entries[0].details["status"] == "granted"

    def test_sends_are_audited(self, session, admin):
        from services.channels import dispatch
        from services.consent import store

        result = ingest(session, admin, [IngestRecord(identifiers={"email": "a@x.com"})])
        profile_id = result.profile_ids[0]
        store.set_consent(session, admin, profile_id, "email", "granted")
        dispatch.send(session, admin, profile_id=profile_id, channel="email", body="hi", subject="s")

        actions = set(session.scalars(select(AuditLog.action)).all())
        assert "message.sent" in actions

    def test_blocked_sends_are_audited_too(self, session, admin):
        from services.channels import dispatch

        result = ingest(session, admin, [IngestRecord(identifiers={"email": "a@x.com"})])
        dispatch.send(
            session, admin, profile_id=result.profile_ids[0], channel="email", body="hi", subject="s"
        )

        entries = session.scalars(
            select(AuditLog).where(AuditLog.action == "message.blocked")
        ).all()
        assert entries[0].details["reason"] == "consent_denied"

    def test_audit_records_distinguish_agents_from_humans(self, session, admin, org):
        segments.create(
            session,
            agent_principal(org.id, "segmentation"),
            "agent seg",
            {"include": {"type": "attribute", "field": "a", "operator": "exists"}},
            origin="agent",
        )
        segments.create(
            session,
            admin,
            "human seg",
            {"include": {"type": "attribute", "field": "a", "operator": "exists"}},
        )

        entries = session.scalars(
            select(AuditLog).where(AuditLog.action == "segment.create")
        ).all()
        assert {e.actor_type for e in entries} == {"agent", "user"}


class TestFRJ3:
    """FR-J3 — agent-generated sends require approval before dispatch."""

    @pytest.fixture
    def agent_campaign(self, session, org, admin):
        agent = agent_principal(org.id, "campaign")
        campaign = campaigns.create(session, agent, "Agent campaign", origin="agent")
        segment = segments.create(
            session,
            agent,
            "Agent audience",
            {"include": {"type": "attribute", "field": "city", "operator": "exists"}},
            origin="agent",
        )
        approval = approvals.request(session, agent, "campaign", campaign.id, {})
        return campaign, segment, approval

    def test_launch_is_refused_without_approval(self, session, admin, agent_campaign):
        from services.journeys import engine

        campaign, segment, _ = agent_campaign
        segments.activate(session, admin, segment.id)
        journey = engine.create(
            session,
            admin,
            "j",
            {
                "entry": "a",
                "nodes": [
                    {"id": "a", "type": "trigger", "event": "e", "next": "s"},
                    {"id": "s", "type": "send", "channel": "email", "body": "hi", "next": "x"},
                    {"id": "x", "type": "exit"},
                ],
            },
        )

        with pytest.raises(ApprovalRequired):
            campaigns.launch(session, admin, campaign.id, journey.id, segment.id)

    def test_agents_cannot_decide_approvals(self, session, org, agent_campaign):
        _, _, approval = agent_campaign
        agent = agent_principal(org.id, "reviewer")

        with pytest.raises(PermissionDenied):
            approvals.decide(session, agent, approval.id, True)

    def test_a_human_cannot_approve_their_own_request(self, session, marketer):
        approval = approvals.request(session, marketer, "campaign", "cmp_x", {})

        with pytest.raises(PermissionDenied, match="someone else"):
            approvals.decide(session, marketer, approval.id, True)

    def test_a_decision_is_final(self, session, admin, agent_campaign):
        _, _, approval = agent_campaign
        approvals.decide(session, admin, approval.id, True)

        with pytest.raises(ValidationFailed, match="already approved"):
            approvals.decide(session, admin, approval.id, False)

    def test_rejection_still_blocks_launch(self, session, admin, agent_campaign):
        campaign, segment, approval = agent_campaign
        approvals.decide(session, admin, approval.id, False, "off brand")
        segments.activate(session, admin, segment.id)

        assert not approvals.is_approved(session, admin.org_id, "campaign", campaign.id)

    def test_agents_cannot_launch_campaigns(self, session, org, agent_campaign):
        campaign, segment, _ = agent_campaign
        agent = agent_principal(org.id, "campaign")

        with pytest.raises(ValidationFailed, match="agents may not launch"):
            campaigns.launch(session, agent, campaign.id, "jny_x", segment.id)

    def test_an_unconfirmed_audience_blocks_launch(self, session, admin, org, agent_campaign):
        campaign, segment, approval = agent_campaign
        approvals.decide(session, admin, approval.id, True)

        # Approved campaign, but the segment is still a draft.
        with pytest.raises(ValidationFailed, match="confirmed"):
            campaigns.launch(session, admin, campaign.id, "jny_x", segment.id)

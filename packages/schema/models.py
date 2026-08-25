"""Core data model (Section 11).

Every tenant-scoped row carries `org_id`; every query in the services layer
filters on it. Extensibility (DR-1) comes from two places: free-form `attributes`
JSON on Profile and Event, and the `AttributeDefinition` registry that declares
custom fields so they can be validated and offered in the segment builder
without a migration to a core table.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column, relationship

from packages.shared.db import Base, utcnow

# JSONB on Postgres (the production target), plain JSON elsewhere so the test
# suite and local dev can run on SQLite with no services up.
JSONType = JSON().with_variant(postgresql.JSONB(), "postgresql")

_ID = String(64)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


# --------------------------------------------------------------------------
# Tenancy and users
# --------------------------------------------------------------------------
class Org(Base, TimestampMixin):
    __tablename__ = "orgs"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # NFR-6: residency is per-org so a region can be pinned per customer.
    region: Mapped[str] = mapped_column(String(32), nullable=False, default="ap-south-1")
    settings: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)


class User(Base, TimestampMixin):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("org_id", "email", name="uq_user_org_email"),)

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="marketer")
    api_key_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


# --------------------------------------------------------------------------
# Module A — profiles, identities, events, consent
# --------------------------------------------------------------------------
class Profile(Base, TimestampMixin):
    """The unified customer record (FR-A4)."""

    __tablename__ = "profiles"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    attributes: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    # Computed traits live separately from ingested attributes so a recompute
    # can never clobber source data (FR-A7).
    traits: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    # Set when this profile loses an identity-resolution merge (FR-A3). The row
    # is kept so historical messages and events still resolve.
    merged_into_id: Mapped[str | None] = mapped_column(_ID, index=True)

    identities: Mapped[list[Identity]] = relationship(
        back_populates="profile", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("ix_profiles_org", "org_id", "updated_at"),)

    @property
    def is_active(self) -> bool:
        return self.merged_into_id is None


class Identity(Base, TimestampMixin):
    """An identifier that resolves to a profile (FR-A3)."""

    __tablename__ = "identities"
    __table_args__ = (
        # The uniqueness that makes resolution deterministic: one (type, value)
        # per org points at exactly one profile.
        UniqueConstraint("org_id", "type", "value", name="uq_identity_org_type_value"),
        Index("ix_identities_profile", "profile_id"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(
        _ID, ForeignKey("profiles.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[str] = mapped_column(String(32), nullable=False)  # email|phone|device|custom:*
    value: Mapped[str] = mapped_column(String(320), nullable=False)  # normalised

    profile: Mapped[Profile] = relationship(back_populates="identities")


class Event(Base):
    """Behavioural and transactional events."""

    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_org_profile_time", "org_id", "profile_id", "occurred_at"),
        Index("ix_events_org_name_time", "org_id", "name", "occurred_at"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(_ID, ForeignKey("profiles.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    properties: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="api")
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Consent(Base):
    """Consent per contact, per channel, per purpose (FR-A6).

    Append-only: a withdrawal is a new row, never an update. The current state is
    the newest row for the (profile, channel, purpose) triple, which keeps the
    full evidence trail DPDP audits ask for (NFR-5).
    """

    __tablename__ = "consents"
    __table_args__ = (
        Index("ix_consent_lookup", "org_id", "profile_id", "channel", "purpose", "recorded_at"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(_ID, ForeignKey("profiles.id"), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    purpose: Mapped[str] = mapped_column(String(64), nullable=False, default="marketing")
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # granted|withdrawn
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="api")
    evidence: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class AttributeDefinition(Base, TimestampMixin):
    """Declared custom attributes (DR-1).

    Lets a customer extend the profile schema without a migration, while keeping
    the segment builder able to list and type-check what it can filter on.
    """

    __tablename__ = "attribute_definitions"
    __table_args__ = (
        UniqueConstraint("org_id", "entity", "key", name="uq_attr_org_entity_key"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    entity: Mapped[str] = mapped_column(String(32), nullable=False, default="profile")
    key: Mapped[str] = mapped_column(String(120), nullable=False)
    data_type: Mapped[str] = mapped_column(String(16), nullable=False, default="string")
    label: Mapped[str | None] = mapped_column(String(200))


# --------------------------------------------------------------------------
# Module B — segments and suppression
# --------------------------------------------------------------------------
class Segment(Base, TimestampMixin):
    __tablename__ = "segments"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    definition: Mapped[dict] = mapped_column(JSONType, nullable=False)
    # "rule" when a human built it, "agent" when AR-1 proposed it. An agent
    # segment stays `draft` until a marketer confirms (FR-B2).
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="rule")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    last_count: Mapped[int | None] = mapped_column(Integer)
    last_computed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SegmentMember(Base):
    __tablename__ = "segment_members"
    __table_args__ = (
        UniqueConstraint("segment_id", "profile_id", name="uq_segment_member"),
        Index("ix_segment_members_segment", "segment_id"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    segment_id: Mapped[str] = mapped_column(
        _ID, ForeignKey("segments.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[str] = mapped_column(_ID, ForeignKey("profiles.id"), nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Suppression(Base):
    """Never-send list (FR-B4, FR-D7).

    Keyed by identity value rather than profile so a hard bounce keeps applying
    after profiles merge or split.
    """

    __tablename__ = "suppressions"
    __table_args__ = (
        UniqueConstraint("org_id", "channel", "value", name="uq_suppression"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    value: Mapped[str] = mapped_column(String(320), nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


# --------------------------------------------------------------------------
# Modules C/D — campaigns, journeys, channels, messages
# --------------------------------------------------------------------------
class Campaign(Base, TimestampMixin):
    __tablename__ = "campaigns"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    goal: Mapped[str | None] = mapped_column(Text)
    brief: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="human")
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)


class ChannelConfig(Base, TimestampMixin):
    """Provider binding per channel (FR-D6).

    Multiple rows per channel form a failover chain ordered by `priority`, so
    swapping or adding a provider never touches a journey definition.
    """

    __tablename__ = "channel_configs"
    __table_args__ = (
        UniqueConstraint("org_id", "channel", "provider", name="uq_channel_provider"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    config: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class Journey(Base, TimestampMixin):
    __tablename__ = "journeys"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    campaign_id: Mapped[str | None] = mapped_column(_ID, ForeignKey("campaigns.id"))
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    definition: Mapped[dict] = mapped_column(JSONType, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)


class JourneyRun(Base):
    """One profile's progress through one journey.

    State lives in the database rather than in memory so the executor is
    restartable, and so the whole thing can be lifted onto Temporal (Section 06)
    without changing what a step does.
    """

    __tablename__ = "journey_runs"
    __table_args__ = (
        UniqueConstraint("journey_id", "profile_id", name="uq_journey_run"),
        Index("ix_journey_runs_due", "org_id", "status", "wait_until"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    journey_id: Mapped[str] = mapped_column(_ID, ForeignKey("journeys.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(_ID, ForeignKey("profiles.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    current_node: Mapped[str | None] = mapped_column(String(120))
    wait_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    context: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    history: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class Message(Base):
    """One dispatch to one recipient, with status and tracking (FR-D1..D3)."""

    __tablename__ = "messages"
    __table_args__ = (
        # NFR-7: the uniqueness that makes a retry a no-op instead of a duplicate.
        UniqueConstraint("org_id", "idempotency_key", name="uq_message_idempotency"),
        Index("ix_messages_org_campaign", "org_id", "campaign_id"),
        Index("ix_messages_org_profile_time", "org_id", "profile_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(_ID, ForeignKey("profiles.id"), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(64))
    campaign_id: Mapped[str | None] = mapped_column(_ID, ForeignKey("campaigns.id"))
    journey_id: Mapped[str | None] = mapped_column(_ID, ForeignKey("journeys.id"))
    recipient: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    template: Mapped[str | None] = mapped_column(String(200))
    payload: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    # queued|sent|delivered|bounced|failed|suppressed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    clicked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InboundMessage(Base):
    """A customer reply (FR-D2 two-way). Phase 2's conversational agent reads
    from here; Phase 1 logs it and makes it visible."""

    __tablename__ = "inbound_messages"
    __table_args__ = (Index("ix_inbound_org_time", "org_id", "received_at"),)

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    profile_id: Mapped[str | None] = mapped_column(_ID, ForeignKey("profiles.id"))
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    sender: Mapped[str] = mapped_column(String(320), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    payload: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


# --------------------------------------------------------------------------
# Module H — conversions
# --------------------------------------------------------------------------
class Conversion(Base):
    """Revenue tied back to a campaign touchpoint (FR-H4)."""

    __tablename__ = "conversions"
    __table_args__ = (Index("ix_conversions_org_campaign", "org_id", "campaign_id"),)

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(_ID, ForeignKey("profiles.id"), nullable=False)
    campaign_id: Mapped[str | None] = mapped_column(_ID, ForeignKey("campaigns.id"))
    message_id: Mapped[str | None] = mapped_column(_ID, ForeignKey("messages.id"))
    # Money in minor units (paise) to keep arithmetic exact.
    value_minor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


# --------------------------------------------------------------------------
# Module J — governance
# --------------------------------------------------------------------------
class Approval(Base):
    """Human-in-the-loop gate for agent output (FR-J3)."""

    __tablename__ = "approvals"
    __table_args__ = (Index("ix_approvals_org_status", "org_id", "status"),)

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[str] = mapped_column(_ID, nullable=False)
    requested_by: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    payload: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(120))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class AuditLog(Base):
    """Append-only record of user and agent actions (FR-J2, AR-NFR1)."""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_org_time", "org_id", "created_at"),)

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(120), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False, default="user")
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(_ID)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class UsageLedger(Base):
    """Metering for messaging and agent consumption (AR-NFR4, NFR-12)."""

    __tablename__ = "usage_ledger"
    __table_args__ = (Index("ix_usage_org_kind_time", "org_id", "kind", "created_at"),)

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    org_id: Mapped[str] = mapped_column(_ID, ForeignKey("orgs.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # message|agent_action
    units: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    details: Mapped[dict] = mapped_column(JSONType, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

"""Segment lifecycle: build, preview, activate, materialise (FR-B1, FR-B4)."""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from packages.schema.models import Profile, Segment, SegmentMember, Suppression
from packages.shared.audit import record
from packages.shared.auth import Principal
from packages.shared.db import utcnow
from packages.shared.errors import NotFound, ValidationFailed
from packages.shared.ids import new_id
from services.segmentation import rules

PREVIEW_SAMPLE_SIZE = 10


def _base_query(session: Session, org_id: str, definition: dict):
    """Profiles matching `definition`, minus every exclusion it declares.

    Exclusions are applied here rather than at send time so the count a marketer
    approves is the count that actually receives the campaign (FR-B4).
    """
    include = definition.get("include") or definition
    predicate = rules.compile_node(org_id, include)

    query = select(Profile).where(
        Profile.org_id == org_id,
        # Merged-away profiles must never appear; their data now lives on the
        # survivor, which matches on its own.
        Profile.merged_into_id.is_(None),
        predicate,
    )

    excluded_segments = definition.get("exclude_segment_ids") or []
    if excluded_segments:
        query = query.where(
            Profile.id.not_in(
                select(SegmentMember.profile_id).where(
                    SegmentMember.segment_id.in_(excluded_segments)
                )
            )
        )

    suppressed_channel = definition.get("exclude_suppressed_on")
    if suppressed_channel:
        from packages.schema.models import Identity  # local: avoids a cycle at import

        from services.consent.gate import CHANNEL_IDENTITY_TYPE

        identity_type = CHANNEL_IDENTITY_TYPE.get(suppressed_channel)
        if identity_type:
            query = query.where(
                Profile.id.not_in(
                    select(Identity.profile_id).where(
                        Identity.org_id == org_id,
                        Identity.type == identity_type,
                        Identity.value.in_(
                            select(Suppression.value).where(
                                Suppression.org_id == org_id,
                                Suppression.channel == suppressed_channel,
                            )
                        ),
                    )
                )
            )

    return query


def preview(session: Session, org_id: str, definition: dict) -> dict:
    """Count and sample without persisting anything — the builder's live preview."""
    rules.validate(definition)
    query = _base_query(session, org_id, definition)

    count = session.scalar(
        select(func.count()).select_from(query.subquery())
    )
    sample = session.scalars(query.limit(PREVIEW_SAMPLE_SIZE)).all()

    include = definition.get("include") or definition
    return {
        "count": int(count or 0),
        "description": rules.describe(include),
        "sample": [
            {"id": p.id, "attributes": p.attributes, "traits": p.traits} for p in sample
        ],
    }


def create(
    session: Session,
    principal: Principal,
    name: str,
    definition: dict,
    description: str | None = None,
    origin: str = "rule",
    status: str | None = None,
) -> Segment:
    principal.require("segment:write")
    rules.validate(definition)

    # An agent-proposed segment always lands as a draft: AR-1's guardrail is
    # "preview and confirm before activation" (Section 09).
    if status is None:
        status = "draft" if origin == "agent" else "active"
    if origin == "agent" and status != "draft":
        raise ValidationFailed("agent-created segments must start as drafts")

    segment = Segment(
        id=new_id("seg"),
        org_id=principal.org_id,
        name=name,
        description=description,
        definition=definition,
        origin=origin,
        status=status,
        created_by=principal.actor_id,
    )
    session.add(segment)
    session.flush()

    record(
        session,
        principal,
        action="segment.create",
        resource_type="segment",
        resource_id=segment.id,
        name=name,
        origin=origin,
        status=status,
    )
    return segment


def get(session: Session, org_id: str, segment_id: str) -> Segment:
    segment = session.scalars(
        select(Segment).where(Segment.org_id == org_id, Segment.id == segment_id)
    ).first()
    if segment is None:
        raise NotFound(f"segment not found: {segment_id}", segment_id=segment_id)
    return segment


def activate(session: Session, principal: Principal, segment_id: str) -> Segment:
    """Confirm a draft segment — the human step behind FR-B2."""
    principal.require("segment:write")
    if principal.is_agent:
        # The agent proposes; a person activates. Enforced, not just documented.
        raise ValidationFailed("agents may not activate segments")

    segment = get(session, principal.org_id, segment_id)
    segment.status = "active"
    session.flush()
    record(
        session,
        principal,
        action="segment.activate",
        resource_type="segment",
        resource_id=segment.id,
    )
    return segment


def member_ids(session: Session, org_id: str, segment_id: str) -> list[str]:
    """Evaluate the segment now and return matching profile ids."""
    segment = get(session, org_id, segment_id)
    query = _base_query(session, org_id, segment.definition)
    return [p.id for p in session.scalars(query).all()]


def materialise(session: Session, principal: Principal, segment_id: str) -> int:
    """Snapshot membership into `segment_members`.

    Phase 1 recomputes on demand. FR-B3 (real-time refresh) replaces the caller,
    not this function: it stays the write path for membership either way.
    """
    principal.require("segment:write")
    segment = get(session, principal.org_id, segment_id)

    matched = member_ids(session, principal.org_id, segment_id)
    session.execute(delete(SegmentMember).where(SegmentMember.segment_id == segment_id))
    for profile_id in matched:
        session.add(
            SegmentMember(
                id=new_id("sgm"),
                org_id=principal.org_id,
                segment_id=segment_id,
                profile_id=profile_id,
            )
        )

    segment.last_count = len(matched)
    segment.last_computed_at = utcnow()
    session.flush()

    record(
        session,
        principal,
        action="segment.materialise",
        resource_type="segment",
        resource_id=segment_id,
        count=len(matched),
    )
    return len(matched)


def matches(session: Session, org_id: str, profile_id: str, definition: dict) -> bool:
    """Does one profile satisfy a rule? Used by journey decision splits (FR-C4)."""
    query = _base_query(session, org_id, definition).where(Profile.id == profile_id)
    count = session.scalar(select(func.count()).select_from(query.subquery()))
    return bool(count)


def list_segments(session: Session, org_id: str) -> list[Segment]:
    return list(
        session.scalars(
            select(Segment)
            .where(Segment.org_id == org_id)
            .order_by(Segment.created_at.desc())
        ).all()
    )

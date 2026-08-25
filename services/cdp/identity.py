"""Identity resolution (FR-A3).

Phase 1 resolves deterministically: identifiers are normalised, then any profiles
sharing an identifier are merged into one. Splink (Section 06) slots in later for
probabilistic matching on name/address — `resolve` is the seam it plugs into, and
everything downstream only ever sees a single surviving profile id.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from packages.schema.models import (
    Consent,
    Conversion,
    Event,
    Identity,
    InboundMessage,
    JourneyRun,
    Message,
    Profile,
    SegmentMember,
)
from packages.shared.db import utcnow
from packages.shared.errors import ValidationFailed
from packages.shared.ids import new_id

# India-first default (Section 02). Numbers already in +CC form keep their code.
DEFAULT_COUNTRY_CODE = "91"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

IDENTITY_TYPES = ("email", "phone", "device")


def normalise(identity_type: str, value: str) -> str:
    """Canonical form for an identifier.

    Normalisation is what makes deterministic matching work: `Meera@Example.COM`
    and `meera@example.com` must land on the same profile.
    """
    if value is None:
        raise ValidationFailed("identity value is required", type=identity_type)
    value = str(value).strip()
    if not value:
        raise ValidationFailed("identity value is required", type=identity_type)

    if identity_type == "email":
        lowered = value.lower()
        if not _EMAIL_RE.match(lowered):
            raise ValidationFailed(f"invalid email: {value}", type=identity_type)
        return lowered

    if identity_type == "phone":
        digits = re.sub(r"[^\d+]", "", value)
        if digits.startswith("+"):
            digits = digits[1:]
        elif digits.startswith("00"):
            digits = digits[2:]
        else:
            # A bare national number gets the default country code. 10 digits is
            # the Indian mobile length; anything longer is assumed to already
            # carry a country code.
            digits = digits.lstrip("0")
            if len(digits) <= 10:
                digits = DEFAULT_COUNTRY_CODE + digits
        if not digits.isdigit() or not (8 <= len(digits) <= 15):
            raise ValidationFailed(f"invalid phone: {value}", type=identity_type)
        return "+" + digits

    if identity_type == "device" or identity_type.startswith("custom:"):
        return value

    raise ValidationFailed(f"unknown identity type: {identity_type}")


@dataclass
class Resolution:
    profile: Profile
    created: bool
    merged_profile_ids: list[str]


def _merge_attributes(profiles: list[Profile]) -> dict:
    """Later-updated values win per key, so a fresher source overwrites a stale one."""
    merged: dict = {}
    for profile in sorted(profiles, key=lambda p: p.updated_at):
        merged.update(profile.attributes or {})
    return merged


def _repoint(session: Session, loser_id: str, survivor_id: str) -> None:
    """Move every child row from the losing profile onto the survivor."""
    for model in (Event, Consent, Message, InboundMessage, Conversion, JourneyRun):
        session.execute(
            update(model)
            .where(model.profile_id == loser_id)
            .values(profile_id=survivor_id)
        )

    # Segment membership is (segment_id, profile_id) unique, so repointing can
    # collide where both profiles were members. Drop the loser's row in that case.
    survivor_segments = set(
        session.scalars(
            select(SegmentMember.segment_id).where(
                SegmentMember.profile_id == survivor_id
            )
        ).all()
    )
    for member in session.scalars(
        select(SegmentMember).where(SegmentMember.profile_id == loser_id)
    ).all():
        if member.segment_id in survivor_segments:
            session.delete(member)
        else:
            member.profile_id = survivor_id

    session.execute(
        update(Identity)
        .where(Identity.profile_id == loser_id)
        .values(profile_id=survivor_id)
    )


def resolve(
    session: Session,
    org_id: str,
    identifiers: dict[str, str],
    attributes: dict | None = None,
) -> Resolution:
    """Find or create the profile for `identifiers`, merging duplicates.

    `identifiers` maps type -> raw value, e.g. ``{"email": "A@B.com", "phone": "98..."}``.
    Passing two identifiers that currently belong to different profiles is the
    signal to merge them — that is how a web visitor and a POS record become one
    person.
    """
    if not identifiers:
        raise ValidationFailed("at least one identifier is required")

    normalised = {t: normalise(t, v) for t, v in identifiers.items() if v is not None}
    if not normalised:
        raise ValidationFailed("at least one identifier is required")

    existing = (
        session.scalars(
            select(Identity).where(
                Identity.org_id == org_id,
                Identity.type.in_(list(normalised)),
                Identity.value.in_(list(normalised.values())),
            )
        ).all()
        if normalised
        else []
    )
    # Guard against a value matching under a different type.
    matches = [i for i in existing if normalised.get(i.type) == i.value]

    candidate_ids = {i.profile_id for i in matches}
    candidates = (
        session.scalars(select(Profile).where(Profile.id.in_(candidate_ids))).all()
        if candidate_ids
        else []
    )
    # Follow merge pointers so a stale identity never resurrects a merged profile.
    candidates = [p for p in candidates if p.is_active]

    merged_ids: list[str] = []
    created = False

    if not candidates:
        profile = Profile(
            id=new_id("prof"), org_id=org_id, attributes=dict(attributes or {}), traits={}
        )
        session.add(profile)
        session.flush()
        created = True
    else:
        # Oldest profile survives so the customer-facing id is stable over time.
        candidates.sort(key=lambda p: p.created_at)
        profile = candidates[0]
        losers = candidates[1:]
        if losers:
            profile.attributes = _merge_attributes(candidates)
            for loser in losers:
                _repoint(session, loser.id, profile.id)
                loser.merged_into_id = profile.id
                merged_ids.append(loser.id)
            session.flush()
        if attributes:
            profile.attributes = {**(profile.attributes or {}), **attributes}
        profile.updated_at = utcnow()

    owned = {
        (i.type, i.value)
        for i in session.scalars(
            select(Identity).where(Identity.profile_id == profile.id)
        ).all()
    }
    for identity_type, value in normalised.items():
        if (identity_type, value) not in owned:
            session.add(
                Identity(
                    id=new_id("idn"),
                    org_id=org_id,
                    profile_id=profile.id,
                    type=identity_type,
                    value=value,
                )
            )
    session.flush()
    return Resolution(profile=profile, created=created, merged_profile_ids=merged_ids)


def active_profile(session: Session, org_id: str, profile_id: str) -> Profile | None:
    """Resolve a possibly-merged profile id to the surviving profile."""
    seen: set[str] = set()
    current = session.get(Profile, profile_id)
    while current is not None and current.merged_into_id:
        if current.id in seen:  # defensive: a cycle would otherwise hang
            return None
        seen.add(current.id)
        current = session.get(Profile, current.merged_into_id)
    if current is None or current.org_id != org_id:
        return None
    return current


def identity_value(session: Session, profile_id: str, identity_type: str) -> str | None:
    """Newest identifier of a type, e.g. the address to send email to."""
    return session.scalars(
        select(Identity.value)
        .where(Identity.profile_id == profile_id, Identity.type == identity_type)
        .order_by(Identity.created_at.desc())
        .limit(1)
    ).first()

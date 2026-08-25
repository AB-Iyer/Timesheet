"""Consent and preference store (FR-A6).

Append-only by design: recording a withdrawal adds a row rather than mutating
one, so the evidence trail a DPDP audit asks for stays intact (NFR-5).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.schema.models import Consent
from packages.shared.audit import record
from packages.shared.auth import Principal
from packages.shared.errors import ValidationFailed
from packages.shared.ids import new_id
from services.cdp import profiles as profile_svc

GRANTED = "granted"
WITHDRAWN = "withdrawn"
STATUSES = (GRANTED, WITHDRAWN)

CHANNELS = ("email", "sms", "whatsapp", "push", "web")
DEFAULT_PURPOSE = "marketing"


def set_consent(
    session: Session,
    principal: Principal,
    profile_id: str,
    channel: str,
    status: str,
    purpose: str = DEFAULT_PURPOSE,
    source: str = "api",
    evidence: dict | None = None,
) -> Consent:
    principal.require("consent:write")
    if status not in STATUSES:
        raise ValidationFailed(f"status must be one of {STATUSES}", status=status)
    if channel not in CHANNELS:
        raise ValidationFailed(f"channel must be one of {CHANNELS}", channel=channel)

    # Resolves through merges so consent recorded against a pre-merge profile id
    # still lands on the surviving profile.
    profile = profile_svc.get_profile(session, principal.org_id, profile_id)

    entry = Consent(
        id=new_id("con"),
        org_id=principal.org_id,
        profile_id=profile.id,
        channel=channel,
        purpose=purpose,
        status=status,
        source=source,
        evidence=evidence or {},
    )
    session.add(entry)
    session.flush()

    record(
        session,
        principal,
        action="consent.set",
        resource_type="consent",
        resource_id=entry.id,
        profile_id=profile.id,
        channel=channel,
        purpose=purpose,
        status=status,
    )
    return entry


def current_status(
    session: Session,
    org_id: str,
    profile_id: str,
    channel: str,
    purpose: str = DEFAULT_PURPOSE,
) -> str | None:
    """Newest recorded status for the triple, or None if never recorded."""
    return session.scalars(
        select(Consent.status)
        .where(
            Consent.org_id == org_id,
            Consent.profile_id == profile_id,
            Consent.channel == channel,
            Consent.purpose == purpose,
        )
        .order_by(Consent.recorded_at.desc(), Consent.id.desc())
        .limit(1)
    ).first()


def history(session: Session, org_id: str, profile_id: str) -> list[Consent]:
    return list(
        session.scalars(
            select(Consent)
            .where(Consent.org_id == org_id, Consent.profile_id == profile_id)
            .order_by(Consent.recorded_at.desc())
        ).all()
    )

"""Suppression list (FR-B4, FR-D7).

Entries are keyed by the delivery address rather than the profile, so a hard
bounce or spam complaint keeps applying even after identity resolution reshapes
profiles around it.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.schema.models import Suppression
from packages.shared.audit import record
from packages.shared.auth import Principal
from packages.shared.ids import new_id

# Reasons that come from delivery feedback rather than a person's choice.
HARD_BOUNCE = "hard_bounce"
COMPLAINT = "complaint"
MANUAL = "manual"
UNSUBSCRIBE = "unsubscribe"


def suppress(
    session: Session,
    org_id: str,
    channel: str,
    value: str,
    reason: str = MANUAL,
    principal: Principal | None = None,
) -> Suppression:
    existing = session.scalars(
        select(Suppression).where(
            Suppression.org_id == org_id,
            Suppression.channel == channel,
            Suppression.value == value,
        )
    ).first()
    if existing is not None:
        return existing

    entry = Suppression(
        id=new_id("sup"), org_id=org_id, channel=channel, value=value, reason=reason
    )
    session.add(entry)
    session.flush()
    if principal is not None:
        record(
            session,
            principal,
            action="suppression.add",
            resource_type="suppression",
            resource_id=entry.id,
            channel=channel,
            reason=reason,
        )
    return entry


def is_suppressed(session: Session, org_id: str, channel: str, value: str) -> bool:
    return (
        session.scalars(
            select(Suppression.id).where(
                Suppression.org_id == org_id,
                Suppression.channel == channel,
                Suppression.value == value,
            )
        ).first()
        is not None
    )


def unsuppress(session: Session, principal: Principal, channel: str, value: str) -> bool:
    principal.require("channel:write")
    entry = session.scalars(
        select(Suppression).where(
            Suppression.org_id == principal.org_id,
            Suppression.channel == channel,
            Suppression.value == value,
        )
    ).first()
    if entry is None:
        return False
    session.delete(entry)
    record(
        session,
        principal,
        action="suppression.remove",
        resource_type="suppression",
        resource_id=entry.id,
        channel=channel,
    )
    return True


def suppressed_values(session: Session, org_id: str, channel: str) -> set[str]:
    return set(
        session.scalars(
            select(Suppression.value).where(
                Suppression.org_id == org_id, Suppression.channel == channel
            )
        ).all()
    )

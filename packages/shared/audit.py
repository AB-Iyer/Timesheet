"""Audit trail helpers (FR-J2, AR-NFR1).

Writes go through `record()` so every sensitive action lands in one table with a
consistent shape, whether a human or an agent performed it.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.schema.models import AuditLog, UsageLedger
from packages.shared.auth import Principal
from packages.shared.ids import new_id


def record(
    session: Session,
    principal: Principal,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    **details: object,
) -> AuditLog:
    entry = AuditLog(
        id=new_id("aud"),
        org_id=principal.org_id,
        actor_id=principal.actor_id,
        actor_type=principal.actor_type,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details=details,
    )
    session.add(entry)
    return entry


def meter(
    session: Session, org_id: str, kind: str, units: int = 1, **details: object
) -> UsageLedger:
    """Record consumption against usage credits (AR-NFR4, NFR-12)."""
    entry = UsageLedger(
        id=new_id("use"), org_id=org_id, kind=kind, units=units, details=details
    )
    session.add(entry)
    return entry


def usage_total(session: Session, org_id: str, kind: str) -> int:
    rows = session.scalars(
        select(UsageLedger.units).where(
            UsageLedger.org_id == org_id, UsageLedger.kind == kind
        )
    ).all()
    return sum(rows)

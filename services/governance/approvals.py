"""Approval workflow for agent output (FR-J3).

Section 00: agent output requires human approval before anything is sent to a
real customer. This module owns that gate. Two rules make it real rather than
decorative:

* An agent principal cannot decide an approval — it can only request one.
* The requester cannot approve their own request.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.schema.models import Approval
from packages.shared.audit import record
from packages.shared.auth import Principal
from packages.shared.db import utcnow
from packages.shared.errors import NotFound, PermissionDenied, ValidationFailed
from packages.shared.ids import new_id

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"


def request(
    session: Session,
    principal: Principal,
    resource_type: str,
    resource_id: str,
    payload: dict | None = None,
) -> Approval:
    approval = Approval(
        id=new_id("apr"),
        org_id=principal.org_id,
        resource_type=resource_type,
        resource_id=resource_id,
        requested_by=principal.actor_id,
        status=PENDING,
        payload=payload or {},
    )
    session.add(approval)
    session.flush()
    record(
        session,
        principal,
        action="approval.request",
        resource_type="approval",
        resource_id=approval.id,
        target_type=resource_type,
        target_id=resource_id,
    )
    return approval


def get(session: Session, org_id: str, approval_id: str) -> Approval:
    approval = session.scalars(
        select(Approval).where(Approval.org_id == org_id, Approval.id == approval_id)
    ).first()
    if approval is None:
        raise NotFound(f"approval not found: {approval_id}", approval_id=approval_id)
    return approval


def decide(
    session: Session,
    principal: Principal,
    approval_id: str,
    approved: bool,
    reason: str | None = None,
) -> Approval:
    principal.require("approval:decide")
    if principal.is_agent:
        raise PermissionDenied("agents may not approve their own output")

    approval = get(session, principal.org_id, approval_id)
    if approval.status != PENDING:
        raise ValidationFailed(
            f"approval is already {approval.status}", status=approval.status
        )
    # Separation of duties applies between humans. When an agent is the requester
    # the marketer who asked for the draft is exactly who should review it —
    # Section 09 makes "marketer approves each artifact" the AR-2 guardrail.
    if approval.requested_by == principal.actor_id:
        raise PermissionDenied("an approval must be decided by someone else")

    approval.status = APPROVED if approved else REJECTED
    approval.decided_by = principal.actor_id
    approval.decided_at = utcnow()
    approval.reason = reason
    session.flush()

    record(
        session,
        principal,
        action=f"approval.{approval.status}",
        resource_type="approval",
        resource_id=approval.id,
        target_type=approval.resource_type,
        target_id=approval.resource_id,
        reason=reason,
    )
    return approval


def pending_for(session: Session, org_id: str) -> list[Approval]:
    return list(
        session.scalars(
            select(Approval)
            .where(Approval.org_id == org_id, Approval.status == PENDING)
            .order_by(Approval.created_at.asc())
        ).all()
    )


def latest_for_resource(
    session: Session, org_id: str, resource_type: str, resource_id: str
) -> Approval | None:
    return session.scalars(
        select(Approval)
        .where(
            Approval.org_id == org_id,
            Approval.resource_type == resource_type,
            Approval.resource_id == resource_id,
        )
        .order_by(Approval.created_at.desc())
        .limit(1)
    ).first()


def is_approved(
    session: Session, org_id: str, resource_type: str, resource_id: str
) -> bool:
    approval = latest_for_resource(session, org_id, resource_type, resource_id)
    return approval is not None and approval.status == APPROVED

"""Module J endpoints — org setup, channel bindings, audit trail (FR-J1, FR-J2, FR-D6)."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from apps.api.deps import CurrentPrincipal, DbSession
from packages.schema.models import AttributeDefinition, AuditLog, ChannelConfig
from packages.shared.audit import record, usage_total
from packages.shared.auth import ROLES
from packages.shared.errors import ValidationFailed
from packages.shared.ids import new_id
from packages.schema.bootstrap import create_user

router = APIRouter(prefix="/v1/admin", tags=["admin"])


class UserIn(BaseModel):
    email: str
    role: str = "marketer"


class ChannelConfigIn(BaseModel):
    channel: str
    provider: str
    config: dict = {}
    priority: int = 100
    enabled: bool = True


class AttributeIn(BaseModel):
    key: str
    data_type: str = "string"
    label: str | None = None
    entity: str = "profile"


@router.post("/users")
def add_user(body: UserIn, session: DbSession, principal: CurrentPrincipal) -> dict:
    """Create a user and return its API key once (FR-J1)."""
    principal.require("channel:write")
    if body.role not in ROLES:
        raise ValidationFailed(f"unknown role '{body.role}'", allowed=sorted(ROLES))

    user, raw_key = create_user(session, principal.org_id, body.email, body.role)
    record(
        session,
        principal,
        action="user.create",
        resource_type="user",
        resource_id=user.id,
        email=body.email,
        role=body.role,
    )
    # The only time the plaintext key exists outside the caller's hands.
    return {"id": user.id, "email": user.email, "role": user.role, "api_key": raw_key}


@router.post("/channels")
def bind_channel(
    body: ChannelConfigIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """Bind a provider to a channel. Lower priority is tried first (FR-D6)."""
    principal.require("channel:write")

    existing = session.scalars(
        select(ChannelConfig).where(
            ChannelConfig.org_id == principal.org_id,
            ChannelConfig.channel == body.channel,
            ChannelConfig.provider == body.provider,
        )
    ).first()

    if existing is None:
        existing = ChannelConfig(
            id=new_id("chn"),
            org_id=principal.org_id,
            channel=body.channel,
            provider=body.provider,
        )
        session.add(existing)

    existing.config = body.config
    existing.priority = body.priority
    existing.enabled = body.enabled
    session.flush()

    record(
        session,
        principal,
        action="channel.bind",
        resource_type="channel",
        resource_id=existing.id,
        channel=body.channel,
        provider=body.provider,
    )
    return {
        "id": existing.id,
        "channel": existing.channel,
        "provider": existing.provider,
        "priority": existing.priority,
        "enabled": existing.enabled,
    }


@router.post("/attributes")
def declare_attribute(
    body: AttributeIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """Declare a custom attribute so it is typed and offered in the builder (DR-1)."""
    principal.require("profile:write")
    existing = session.scalars(
        select(AttributeDefinition).where(
            AttributeDefinition.org_id == principal.org_id,
            AttributeDefinition.entity == body.entity,
            AttributeDefinition.key == body.key,
        )
    ).first()
    if existing is None:
        existing = AttributeDefinition(
            id=new_id("atr"),
            org_id=principal.org_id,
            entity=body.entity,
            key=body.key,
        )
        session.add(existing)
    existing.data_type = body.data_type
    existing.label = body.label
    session.flush()
    return {
        "id": existing.id,
        "key": existing.key,
        "entity": existing.entity,
        "data_type": existing.data_type,
    }


@router.get("/audit")
def audit_log(
    session: DbSession, principal: CurrentPrincipal, limit: int = 100
) -> dict:
    """Read the append-only action log (FR-J2)."""
    principal.require("audit:read")
    rows = session.scalars(
        select(AuditLog)
        .where(AuditLog.org_id == principal.org_id)
        .order_by(AuditLog.created_at.desc())
        .limit(min(limit, 500))
    ).all()
    return {
        "entries": [
            {
                "id": r.id,
                "actor_id": r.actor_id,
                "actor_type": r.actor_type,
                "action": r.action,
                "resource_type": r.resource_type,
                "resource_id": r.resource_id,
                "details": r.details,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
    }


@router.get("/usage")
def usage(session: DbSession, principal: CurrentPrincipal) -> dict:
    """Consumption against usage credits (AR-NFR4, NFR-12)."""
    principal.require("audit:read")
    return {
        "messages": usage_total(session, principal.org_id, "message"),
        "agent_actions": usage_total(session, principal.org_id, "agent_action"),
    }

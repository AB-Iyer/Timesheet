"""Module D endpoints — sending and delivery feedback (FR-D1, FR-D2, FR-D7)."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from apps.api.deps import CurrentPrincipal, DbSession
from packages.schema.models import InboundMessage, Message
from packages.shared.ids import new_id
from services.cdp import identity as identity_svc
from services.channels import dispatch
from services.segmentation import service as segment_svc

router = APIRouter(prefix="/v1", tags=["messages"])


class SendIn(BaseModel):
    profile_id: str
    channel: str
    body: str = ""
    subject: str | None = None
    template: str | None = None
    payload: dict = {}
    campaign_id: str | None = None
    purpose: str = "marketing"
    idempotency_key: str | None = None


class SegmentSendIn(BaseModel):
    segment_id: str
    channel: str
    body: str
    subject: str | None = None
    template: str | None = None
    campaign_id: str | None = None
    purpose: str = "marketing"


class ReceiptIn(BaseModel):
    provider_message_id: str | None = None
    message_id: str | None = None
    status: str
    detail: str | None = None


class InboundIn(BaseModel):
    channel: str
    sender: str
    body: str = ""
    payload: dict = {}


def _serialise(message: Message) -> dict:
    return {
        "id": message.id,
        "profile_id": message.profile_id,
        "channel": message.channel,
        "provider": message.provider,
        "recipient": message.recipient,
        "subject": message.subject,
        "status": message.status,
        "error": message.error,
        "campaign_id": message.campaign_id,
        "created_at": message.created_at.isoformat(),
        "sent_at": message.sent_at.isoformat() if message.sent_at else None,
    }


@router.post("/messages/send")
def send_message(body: SendIn, session: DbSession, principal: CurrentPrincipal) -> dict:
    """Send one message. A consent block returns status `suppressed`, not an error."""
    message = dispatch.send(
        session,
        principal,
        profile_id=body.profile_id,
        channel=body.channel,
        body=body.body,
        subject=body.subject,
        template=body.template,
        payload=body.payload,
        campaign_id=body.campaign_id,
        purpose=body.purpose,
        idempotency_key=body.idempotency_key,
    )
    return _serialise(message)


@router.post("/messages/send-to-segment")
def send_to_segment(
    body: SegmentSendIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    principal.require("message:send")
    profile_ids = segment_svc.member_ids(session, principal.org_id, body.segment_id)
    return dispatch.send_to_segment(
        session,
        principal,
        profile_ids=profile_ids,
        channel=body.channel,
        body=body.body,
        subject=body.subject,
        template=body.template,
        campaign_id=body.campaign_id,
        purpose=body.purpose,
    )


@router.get("/messages/{message_id}")
def get_message(message_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("message:read")
    message = session.scalars(
        select(Message).where(
            Message.org_id == principal.org_id, Message.id == message_id
        )
    ).first()
    if message is None:
        from packages.shared.errors import NotFound

        raise NotFound(f"message not found: {message_id}")
    return _serialise(message)


@router.post("/webhooks/receipts")
def delivery_receipt(
    body: ReceiptIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """Provider delivery receipt or bounce. A bounce suppresses the address."""
    principal.require("message:send")
    message = dispatch.record_receipt(
        session,
        principal.org_id,
        provider_message_id=body.provider_message_id,
        message_id=body.message_id,
        status=body.status,
        detail=body.detail,
    )
    return {"updated": message is not None, "status": message.status if message else None}


@router.post("/track/{message_id}/{kind}")
def track(
    message_id: str, kind: str, session: DbSession, principal: CurrentPrincipal
) -> dict:
    """Record an open or click (FR-D1)."""
    principal.require("message:send")
    message = dispatch.record_engagement(session, principal.org_id, message_id, kind)
    return {"recorded": message is not None, "kind": kind}


@router.post("/webhooks/inbound")
def inbound(body: InboundIn, session: DbSession, principal: CurrentPrincipal) -> dict:
    """Log a customer reply (FR-D2 two-way).

    Phase 1 records and links it to a profile; AR-3 (Phase 2) reads from here.
    """
    principal.require("message:send")

    identity_type = "phone" if body.channel in ("sms", "whatsapp") else "email"
    profile_id = None
    try:
        normalised = identity_svc.normalise(identity_type, body.sender)
        resolution = identity_svc.resolve(
            session, principal.org_id, {identity_type: normalised}
        )
        profile_id = resolution.profile.id
    except Exception:  # noqa: BLE001 - an unknown sender must still be logged
        profile_id = None

    entry = InboundMessage(
        id=new_id("inb"),
        org_id=principal.org_id,
        profile_id=profile_id,
        channel=body.channel,
        sender=body.sender,
        body=body.body,
        payload=body.payload,
    )
    session.add(entry)
    session.flush()
    return {"id": entry.id, "profile_id": profile_id, "channel": entry.channel}

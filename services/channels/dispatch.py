"""The send path — every outbound message in the product goes through here.

Guarantees, in order of application:

* **Consent** — an adapter is only ever called with a `SendClearance` minted by
  `services.consent.gate` (Section 00, Section 13).
* **Idempotency** — a send is identified by `(org_id, idempotency_key)`. Retrying
  a key that already reached the customer returns the original message instead of
  sending again (NFR-7).
* **Failover** — providers are tried in the order `registry.provider_chain`
  returns. A permanent rejection stops the chain; a transient one moves to the
  next provider (FR-D6).
* **Deliverability** — permanent rejections suppress the address so later sends
  skip it without another provider round trip (FR-D7).

Policy denials are returned, not raised: a bulk send to 50k contacts must record
why each one was skipped and keep going. Callers that need a hard failure check
`Message.status`.
"""

from __future__ import annotations

import hashlib

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.schema.models import Message
from packages.shared.audit import meter, record
from packages.shared.auth import Principal
from packages.shared.db import utcnow
from packages.shared.errors import (
    ConsentDenied,
    FrequencyCapExceeded,
    ProviderError,
    SuppressedRecipient,
)
from packages.shared.ids import new_id
from services.cdp import profiles as profile_svc
from services.channels import registry, rendering
from services.channels.base import OutboundMessage
from services.consent import gate, store, suppression

# Statuses meaning the message already reached a provider. Re-dispatching one of
# these with the same key must be a no-op — that is the no-duplicate-delivery
# guarantee (NFR-7).
#
# `suppressed` is deliberately absent: a policy block is a statement about the
# contact's state right now, not about the content. Once consent is granted the
# same message must become sendable, so a blocked attempt never permanently
# poisons its idempotency key.
TERMINAL_STATUSES = ("sent", "delivered", "bounced")


def _derive_key(
    org_id: str, profile_id: str, channel: str, template: str | None, body: str
) -> str:
    """Stable key for callers that do not supply one.

    Same recipient + same content on the same channel is treated as the same
    send, which is the behaviour a journey step re-running after a crash needs.
    """
    digest = hashlib.sha256(
        "|".join([org_id, profile_id, channel, template or "", body]).encode("utf-8")
    ).hexdigest()
    return f"auto-{digest[:32]}"


def _existing(session: Session, org_id: str, key: str) -> Message | None:
    return session.scalars(
        select(Message).where(Message.org_id == org_id, Message.idempotency_key == key)
    ).first()


def send(
    session: Session,
    principal: Principal,
    *,
    profile_id: str,
    channel: str,
    body: str = "",
    subject: str | None = None,
    template: str | None = None,
    payload: dict | None = None,
    campaign_id: str | None = None,
    journey_id: str | None = None,
    purpose: str = store.DEFAULT_PURPOSE,
    idempotency_key: str | None = None,
    enforce_frequency_cap: bool = True,
) -> Message:
    """Render, authorise and deliver one message. Returns the Message record."""
    principal.require("message:send")
    org_id = principal.org_id
    payload = dict(payload or {})

    # --- personalise before keying so different content is a different send ---
    profile_view = profile_svc.unified_view(session, org_id, profile_id)
    context = rendering.personalisation_context(profile_view)
    rendered_body = rendering.render(body, context)
    rendered_subject = rendering.render(subject, context) if subject else None
    resolved_profile_id = profile_view["id"]

    key = idempotency_key or _derive_key(
        org_id, resolved_profile_id, channel, template, rendered_body
    )

    message = _existing(session, org_id, key)
    if message is not None and message.status in TERMINAL_STATUSES:
        # Already handled. Returning the original row is what makes a retry safe.
        return message

    # --- the gate: nothing below this line runs without a clearance -----------
    try:
        clearance = gate.clear_to_send(
            session,
            org_id,
            resolved_profile_id,
            channel,
            purpose,
            enforce_frequency_cap=enforce_frequency_cap,
        )
    except (ConsentDenied, SuppressedRecipient, FrequencyCapExceeded) as exc:
        blocked = message or Message(
            id=new_id("msg"),
            org_id=org_id,
            profile_id=resolved_profile_id,
            channel=channel,
            recipient="",
            idempotency_key=key,
        )
        blocked.status = "suppressed"
        blocked.error = f"{exc.code}: {exc.message}"
        blocked.campaign_id = campaign_id
        blocked.journey_id = journey_id
        blocked.subject = rendered_subject
        blocked.body = rendered_body
        blocked.template = template
        session.add(blocked)
        session.flush()
        record(
            session,
            principal,
            action="message.blocked",
            resource_type="message",
            resource_id=blocked.id,
            channel=channel,
            reason=exc.code,
            profile_id=resolved_profile_id,
        )
        return blocked

    if message is None:
        message = Message(
            id=new_id("msg"),
            org_id=org_id,
            profile_id=clearance.profile_id,
            channel=channel,
            recipient=clearance.recipient,
            idempotency_key=key,
        )
        session.add(message)

    message.recipient = clearance.recipient
    message.subject = rendered_subject
    message.body = rendered_body
    message.template = template
    message.campaign_id = campaign_id
    message.journey_id = journey_id
    message.status = "queued"
    message.error = None
    # The consent row that authorised this send, kept with the message so an
    # auditor can trace dispatch -> evidence without a join through time.
    payload["consent_id"] = clearance.consent_id
    payload["purpose"] = clearance.purpose
    message.payload = payload
    # Reserve the idempotency key before contacting any provider, so a concurrent
    # duplicate collides here rather than sending twice.
    session.flush()

    outbound = OutboundMessage(
        channel=channel,
        recipient=clearance.recipient,
        body=rendered_body,
        subject=rendered_subject,
        template=template,
        payload=payload,
    )

    last_error: ProviderError | None = None
    for adapter, config in registry.provider_chain(session, org_id, channel):
        try:
            result = adapter.send(outbound, config)
        except ProviderError as exc:
            last_error = exc
            if exc.permanent:
                # Another provider would be told the same thing.
                break
            continue

        message.provider = adapter.name
        message.provider_message_id = result.provider_message_id
        message.status = result.status
        message.sent_at = utcnow()
        message.error = None
        session.flush()

        meter(session, org_id, "message", 1, channel=channel, provider=adapter.name)
        record(
            session,
            principal,
            action="message.sent",
            resource_type="message",
            resource_id=message.id,
            channel=channel,
            provider=adapter.name,
            campaign_id=campaign_id,
        )
        return message

    # Every provider refused.
    message.error = last_error.message if last_error else "no provider available"
    if last_error is not None and last_error.permanent:
        message.status = "failed"
        suppression.suppress(
            session,
            org_id,
            channel,
            clearance.recipient,
            reason=suppression.HARD_BOUNCE,
        )
    else:
        # Transient: stay queued so a retry with the same key resumes here
        # rather than creating a second message.
        message.status = "queued"
    session.flush()

    record(
        session,
        principal,
        action="message.failed",
        resource_type="message",
        resource_id=message.id,
        channel=channel,
        error=message.error,
        permanent=bool(last_error and last_error.permanent),
    )
    return message


def send_to_segment(
    session: Session,
    principal: Principal,
    *,
    profile_ids: list[str],
    channel: str,
    body: str,
    subject: str | None = None,
    template: str | None = None,
    campaign_id: str | None = None,
    journey_id: str | None = None,
    purpose: str = store.DEFAULT_PURPOSE,
) -> dict:
    """Fan a campaign out across profiles, counting outcomes by status."""
    counts = {"sent": 0, "suppressed": 0, "failed": 0, "queued": 0}
    message_ids: list[str] = []
    for profile_id in profile_ids:
        message = send(
            session,
            principal,
            profile_id=profile_id,
            channel=channel,
            body=body,
            subject=subject,
            template=template,
            campaign_id=campaign_id,
            journey_id=journey_id,
            purpose=purpose,
        )
        counts[message.status] = counts.get(message.status, 0) + 1
        message_ids.append(message.id)
    return {"counts": counts, "message_ids": message_ids}


# --------------------------------------------------------------------------
# Delivery feedback (FR-D1 tracking, FR-D7 bounce handling)
# --------------------------------------------------------------------------
def record_receipt(
    session: Session,
    org_id: str,
    *,
    provider_message_id: str | None = None,
    message_id: str | None = None,
    status: str,
    detail: str | None = None,
) -> Message | None:
    """Apply a provider delivery receipt or bounce notification."""
    query = select(Message).where(Message.org_id == org_id)
    if message_id:
        query = query.where(Message.id == message_id)
    elif provider_message_id:
        query = query.where(Message.provider_message_id == provider_message_id)
    else:
        return None

    message = session.scalars(query).first()
    if message is None:
        return None

    message.status = status
    if status == "delivered":
        message.delivered_at = utcnow()
    elif status in ("bounced", "failed"):
        message.error = detail
        if status == "bounced":
            # A bounced address stays suppressed; that is what protects sender
            # reputation across later campaigns (NFR-9).
            suppression.suppress(
                session,
                org_id,
                message.channel,
                message.recipient,
                reason=suppression.HARD_BOUNCE,
            )
    session.flush()
    return message


def record_engagement(
    session: Session, org_id: str, message_id: str, kind: str
) -> Message | None:
    """Record an open or a click (FR-D1)."""
    message = session.scalars(
        select(Message).where(Message.org_id == org_id, Message.id == message_id)
    ).first()
    if message is None:
        return None

    now = utcnow()
    if kind == "open" and message.opened_at is None:
        message.opened_at = now
    elif kind == "click":
        if message.clicked_at is None:
            message.clicked_at = now
        # A click implies an open even when the tracking pixel was blocked.
        if message.opened_at is None:
            message.opened_at = now
    session.flush()
    return message

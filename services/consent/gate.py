"""The consent gate — the one enforcement point in the send path.

Section 00 states the constraint: consent is enforced at send time, not just
captured, and no message dispatches without a valid consent record. Section 13
adds that no channel adapter may bypass it.

That is enforced structurally rather than by convention. `clear_to_send()` is the
only function that can mint a `SendClearance`, and `services.channels.dispatch`
requires one before it will call an adapter. An adapter reached without a
clearance has nothing to send to.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from packages.schema.models import Consent, Message, Org
from packages.shared.config import get_settings
from packages.shared.db import utcnow
from packages.shared.errors import (
    ConsentDenied,
    FrequencyCapExceeded,
    SuppressedRecipient,
    ValidationFailed,
)
from services.cdp import identity as identity_svc
from services.cdp import profiles as profile_svc
from services.consent import store, suppression

# Which identifier a channel delivers to.
CHANNEL_IDENTITY_TYPE = {
    "email": "email",
    "sms": "phone",
    "whatsapp": "phone",
    "push": "device",
    "web": "device",
}

# Statuses that count against a contact's frequency budget. A suppressed or
# failed send never reached the person, so it must not consume their allowance.
_COUNTED_STATUSES = ("queued", "sent", "delivered")

# Sentinel proving a clearance came from this module.
_ISSUER = object()


@dataclass(frozen=True)
class SendClearance:
    """Proof that one specific send passed every guardrail.

    Carries the consent row id so the resulting Message can point at the exact
    evidence that authorised it (NFR-5).
    """

    org_id: str
    profile_id: str
    channel: str
    purpose: str
    recipient: str
    consent_id: str
    issued_at: object = field(default=None, compare=False)
    _issued_by: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._issued_by is not _ISSUER:
            raise RuntimeError(
                "SendClearance may only be issued by services.consent.gate.clear_to_send"
            )


def _latest_consent(
    session: Session, org_id: str, profile_id: str, channel: str, purpose: str
) -> Consent | None:
    return session.scalars(
        select(Consent)
        .where(
            Consent.org_id == org_id,
            Consent.profile_id == profile_id,
            Consent.channel == channel,
            Consent.purpose == purpose,
        )
        .order_by(Consent.recorded_at.desc(), Consent.id.desc())
        .limit(1)
    ).first()


def _frequency_cap(session: Session, org_id: str) -> int:
    org = session.get(Org, org_id)
    settings = get_settings()
    if org is not None:
        configured = (org.settings or {}).get("frequency_cap_per_day")
        if isinstance(configured, int) and configured > 0:
            return configured
    return settings.default_frequency_cap_per_day


def clear_to_send(
    session: Session,
    org_id: str,
    profile_id: str,
    channel: str,
    purpose: str = store.DEFAULT_PURPOSE,
    *,
    enforce_frequency_cap: bool = True,
) -> SendClearance:
    """Authorise one send, or raise explaining why it may not happen.

    Order matters: identity, then suppression, then consent, then frequency. The
    caller gets the most specific reason, and the cheapest checks run first.
    """
    if channel not in CHANNEL_IDENTITY_TYPE:
        raise ValidationFailed(f"unknown channel: {channel}", channel=channel)

    profile = profile_svc.get_profile(session, org_id, profile_id)

    identity_type = CHANNEL_IDENTITY_TYPE[channel]
    recipient = identity_svc.identity_value(session, profile.id, identity_type)
    if not recipient:
        raise ConsentDenied(
            f"profile has no {identity_type} to reach on {channel}",
            profile_id=profile.id,
            channel=channel,
        )

    if suppression.is_suppressed(session, org_id, channel, recipient):
        raise SuppressedRecipient(
            f"{recipient} is suppressed on {channel}",
            profile_id=profile.id,
            channel=channel,
        )

    consent = _latest_consent(session, org_id, profile.id, channel, purpose)
    if consent is None:
        # Strict reading of the Section 00 constraint: absence of a record is not
        # permission. An org that sends transactional traffic records consent for
        # that purpose explicitly rather than relying on a silent default.
        raise ConsentDenied(
            f"no consent record for {channel}/{purpose}",
            profile_id=profile.id,
            channel=channel,
            purpose=purpose,
        )
    if consent.status != store.GRANTED:
        raise ConsentDenied(
            f"consent for {channel}/{purpose} is {consent.status}",
            profile_id=profile.id,
            channel=channel,
            purpose=purpose,
            status=consent.status,
        )

    if enforce_frequency_cap:
        cap = _frequency_cap(session, org_id)
        since = utcnow() - timedelta(days=1)
        recent = session.scalar(
            select(func.count(Message.id)).where(
                Message.org_id == org_id,
                Message.profile_id == profile.id,
                Message.status.in_(_COUNTED_STATUSES),
                Message.created_at >= since,
            )
        )
        if (recent or 0) >= cap:
            raise FrequencyCapExceeded(
                f"contact reached the {cap}/day message cap",
                profile_id=profile.id,
                cap=cap,
                sent_last_24h=int(recent or 0),
            )

    return SendClearance(
        org_id=org_id,
        profile_id=profile.id,
        channel=channel,
        purpose=purpose,
        recipient=recipient,
        consent_id=consent.id,
        issued_at=utcnow(),
        _issued_by=_ISSUER,
    )


def explain(
    session: Session,
    org_id: str,
    profile_id: str,
    channel: str,
    purpose: str = store.DEFAULT_PURPOSE,
) -> dict:
    """Non-raising form for previews and segment counts."""
    try:
        clearance = clear_to_send(session, org_id, profile_id, channel, purpose)
    except (ConsentDenied, SuppressedRecipient, FrequencyCapExceeded) as exc:
        return {"allowed": False, "reason": exc.code, "message": exc.message}
    return {"allowed": True, "recipient": clearance.recipient}

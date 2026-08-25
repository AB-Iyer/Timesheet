"""Provider registry and failover chain (FR-D6).

A journey step names a *channel*, never a provider. Which provider carries it —
and what happens when that provider is down — is resolved here from
`ChannelConfig`, so switching or adding a BSP/ESP requires no journey rebuild.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.shared.config import get_settings
from packages.shared.errors import ValidationFailed
from packages.schema.models import ChannelConfig
from services.channels.base import ChannelAdapter
from services.channels.providers import (
    ConsoleAdapter,
    SmsGatewayAdapter,
    SmtpEmailAdapter,
    WhatsAppCloudAdapter,
)

# The console adapter is a process-wide singleton so dev tooling and tests can
# read back what "went out" without reaching into dispatch.
console_adapter = ConsoleAdapter()

_ADAPTERS: dict[str, ChannelAdapter] = {}


def register(adapter: ChannelAdapter) -> None:
    _ADAPTERS[adapter.name] = adapter


def _install_defaults() -> None:
    _ADAPTERS.clear()
    for adapter in (
        console_adapter,
        SmtpEmailAdapter(),
        WhatsAppCloudAdapter(),
        SmsGatewayAdapter(),
    ):
        _ADAPTERS[adapter.name] = adapter


_install_defaults()


def reset() -> None:
    """Restore the default adapter set (used between tests)."""
    _install_defaults()
    console_adapter.clear()


def get_adapter(name: str) -> ChannelAdapter:
    adapter = _ADAPTERS.get(name)
    if adapter is None:
        raise ValidationFailed(f"unknown channel provider: {name}", provider=name)
    return adapter


def _default_provider(channel: str) -> str:
    settings = get_settings()
    return {
        "email": settings.email_provider,
        "sms": settings.sms_provider,
        "whatsapp": settings.whatsapp_provider,
    }.get(channel, "console")


def provider_chain(
    session: Session, org_id: str, channel: str
) -> list[tuple[ChannelAdapter, dict]]:
    """Adapters to try for `channel`, in failover order.

    Falls back to the configured default provider when an org has no explicit
    bindings, so a fresh tenant can send without setup in dev.
    """
    rows = session.scalars(
        select(ChannelConfig)
        .where(
            ChannelConfig.org_id == org_id,
            ChannelConfig.channel == channel,
            ChannelConfig.enabled.is_(True),
        )
        .order_by(ChannelConfig.priority.asc(), ChannelConfig.created_at.asc())
    ).all()

    if rows:
        return [(get_adapter(row.provider), row.config or {}) for row in rows]

    return [(get_adapter(_default_provider(channel)), {})]

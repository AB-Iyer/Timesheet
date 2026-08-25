"""Channel adapter contract (FR-D6).

Adapters know how to hand one message to one provider and nothing else — no
consent logic, no persistence, no retry policy. That keeps `dispatch` the only
place where a send decision is made, and makes a new provider a small, testable
class.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

CHANNELS = ("email", "sms", "whatsapp", "push", "web")


@dataclass(frozen=True)
class OutboundMessage:
    """A rendered message, ready for a provider."""

    channel: str
    recipient: str
    body: str
    subject: str | None = None
    template: str | None = None
    payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderResult:
    provider_message_id: str | None = None
    status: str = "sent"
    details: dict = field(default_factory=dict)


@runtime_checkable
class ChannelAdapter(Protocol):
    name: str
    channel: str

    def send(self, message: OutboundMessage, config: dict) -> ProviderResult:
        """Deliver the message or raise `ProviderError`.

        Raise with `permanent=True` for a rejection that retrying or failing over
        cannot fix (invalid address, template not approved) — the send path turns
        those into suppressions rather than retries.
        """
        ...

"""Concrete channel adapters (FR-D1, FR-D2, FR-D3).

Each is thin on purpose. The interesting behaviour — consent, idempotency,
failover, suppression — lives in `dispatch`, so these only translate an
`OutboundMessage` into one provider's wire format.
"""

from __future__ import annotations

import smtplib
import uuid
from email.message import EmailMessage

import httpx

from packages.shared.config import get_settings
from packages.shared.errors import ProviderError
from services.channels.base import OutboundMessage, ProviderResult

# --------------------------------------------------------------------------
# Dev adapter
# --------------------------------------------------------------------------
class ConsoleAdapter:
    """Records sends in memory instead of dialling out.

    The default in dev and tests: exercising the real send path end to end
    without a live MTA, WhatsApp number or SMPP link.
    """

    channel = "*"

    def __init__(self, channel: str = "*") -> None:
        self.channel = channel
        self.name = "console"
        self.outbox: list[OutboundMessage] = []

    def send(self, message: OutboundMessage, config: dict) -> ProviderResult:
        # Lets tests drive the failure paths without monkeypatching internals.
        if config.get("fail_permanently"):
            raise ProviderError(
                config.get("failure_message", "rejected by console adapter"),
                permanent=True,
            )
        if config.get("fail"):
            raise ProviderError(
                config.get("failure_message", "console adapter transient failure")
            )
        self.outbox.append(message)
        return ProviderResult(provider_message_id=f"console-{uuid.uuid4().hex[:12]}")

    def clear(self) -> None:
        self.outbox.clear()


# --------------------------------------------------------------------------
# Email — self-hosted MTA (Postal / Haraka), Section 06
# --------------------------------------------------------------------------
class SmtpEmailAdapter:
    name = "smtp"
    channel = "email"

    def send(self, message: OutboundMessage, config: dict) -> ProviderResult:
        settings = get_settings()
        host = config.get("host") or settings.smtp_host
        port = int(config.get("port") or settings.smtp_port)
        sender = config.get("from") or settings.email_from

        mail = EmailMessage()
        mail["From"] = sender
        mail["To"] = message.recipient
        mail["Subject"] = message.subject or ""
        message_id = f"<{uuid.uuid4().hex}@{sender.split('@')[-1]}>"
        mail["Message-ID"] = message_id
        mail.set_content(message.body)
        if message.payload.get("html"):
            mail.add_alternative(message.payload["html"], subtype="html")

        try:
            with smtplib.SMTP(host, port, timeout=30) as smtp:
                if config.get("starttls"):
                    smtp.starttls()
                if config.get("username"):
                    smtp.login(config["username"], config.get("password", ""))
                smtp.send_message(mail)
        except smtplib.SMTPRecipientsRefused as exc:
            # The address itself is bad — failing over to another MTA would only
            # repeat the rejection, so mark it permanent and let dispatch suppress.
            raise ProviderError(
                f"recipient refused: {message.recipient}", permanent=True
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise ProviderError(f"smtp send failed: {exc}") from exc

        return ProviderResult(provider_message_id=message_id)


# --------------------------------------------------------------------------
# WhatsApp — official Meta Cloud API only (Section 06 warning)
# --------------------------------------------------------------------------
class WhatsAppCloudAdapter:
    """Meta WhatsApp Cloud API.

    Section 06 is explicit that unofficial browser-automation libraries violate
    Meta's terms and get numbers banned, so this is the only WhatsApp path.
    Outside a session window Meta accepts template messages only, which is why
    `template` drives the request shape.
    """

    name = "meta_cloud"
    channel = "whatsapp"

    def send(self, message: OutboundMessage, config: dict) -> ProviderResult:
        settings = get_settings()
        phone_number_id = config.get("phone_number_id") or settings.whatsapp_phone_number_id
        token = config.get("access_token") or settings.whatsapp_access_token
        base = config.get("api_base") or settings.whatsapp_api_base
        if not phone_number_id or not token:
            raise ProviderError(
                "WhatsApp is not configured (phone_number_id / access_token)",
                permanent=True,
            )

        to = message.recipient.lstrip("+")
        if message.template:
            body: dict = {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "template",
                "template": {
                    "name": message.template,
                    "language": {"code": message.payload.get("language", "en")},
                },
            }
            components = message.payload.get("components")
            if components:
                body["template"]["components"] = components
        else:
            body = {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "text",
                "text": {"body": message.body},
            }

        try:
            response = httpx.post(
                f"{base}/{phone_number_id}/messages",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"whatsapp request failed: {exc}") from exc

        if response.status_code >= 500 or response.status_code == 429:
            raise ProviderError(
                f"whatsapp provider error {response.status_code}", status=response.status_code
            )
        if response.status_code >= 400:
            # 4xx from Meta means the request itself is wrong (unapproved
            # template, invalid number). Retrying sends the same bad request.
            raise ProviderError(
                f"whatsapp rejected the message: {response.text[:300]}",
                permanent=True,
                status=response.status_code,
            )

        data = response.json()
        provider_id = None
        messages = data.get("messages")
        if isinstance(messages, list) and messages:
            provider_id = messages[0].get("id")
        return ProviderResult(provider_message_id=provider_id, details=data)


# --------------------------------------------------------------------------
# SMS — Jasmin / Kannel HTTP front end
# --------------------------------------------------------------------------
class SmsGatewayAdapter:
    name = "jasmin"
    channel = "sms"

    def send(self, message: OutboundMessage, config: dict) -> ProviderResult:
        settings = get_settings()
        url = config.get("url") or settings.sms_gateway_url
        params = {
            "to": message.recipient,
            "from": config.get("sender_id") or settings.sms_sender_id,
            "content": message.body,
        }
        if config.get("username"):
            params["username"] = config["username"]
            params["password"] = config.get("password", "")

        try:
            response = httpx.get(url, params=params, timeout=30.0)
        except httpx.HTTPError as exc:
            raise ProviderError(f"sms request failed: {exc}") from exc

        if response.status_code >= 500:
            raise ProviderError(f"sms gateway error {response.status_code}")
        if response.status_code >= 400:
            raise ProviderError(
                f"sms gateway rejected: {response.text[:200]}", permanent=True
            )
        return ProviderResult(provider_message_id=response.text.strip()[:200] or None)

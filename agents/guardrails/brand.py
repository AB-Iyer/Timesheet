"""Brand and safety guardrails on agent output (FR-J4).

Phase 1 needs the enforcement point to exist even though FR-J4 lands in Phase 2:
Section 09 says every agent respects brand guardrails, so agent-generated copy is
checked here before it is ever stored as a draft. Rules are per-org config; the
Guardrails AI / NeMo integration (Section 07) replaces `check()`'s internals
without moving the call sites.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from packages.schema.models import Org

# Applied to every org regardless of configuration — these are the claims that
# create legal exposure rather than merely sounding off-brand.
UNIVERSAL_BANNED = (
    "guaranteed returns",
    "risk-free",
    "no questions asked refund",
    "100% guaranteed",
    "act now or lose",
)

DEFAULT_MAX_LENGTH = {"email": 5000, "sms": 320, "whatsapp": 1024, "push": 240}


@dataclass
class GuardrailReport:
    passed: bool
    violations: list[str] = field(default_factory=list)

    def raise_for_status(self) -> None:
        from packages.shared.errors import ValidationFailed

        if not self.passed:
            raise ValidationFailed(
                "content failed brand guardrails", violations=self.violations
            )


def rules_for(session: Session, org_id: str) -> dict:
    org = session.get(Org, org_id)
    configured = (org.settings or {}).get("brand_guardrails", {}) if org else {}
    return configured if isinstance(configured, dict) else {}


def check(
    session: Session, org_id: str, content: str, channel: str = "email"
) -> GuardrailReport:
    """Validate one piece of generated copy against brand rules."""
    violations: list[str] = []
    text = content or ""
    lowered = text.lower()

    config = rules_for(session, org_id)

    banned = list(UNIVERSAL_BANNED) + [
        str(w).lower() for w in (config.get("banned_phrases") or [])
    ]
    for phrase in banned:
        if phrase in lowered:
            violations.append(f"contains banned phrase: '{phrase}'")

    max_length = (config.get("max_length") or {}).get(
        channel, DEFAULT_MAX_LENGTH.get(channel, 5000)
    )
    if len(text) > max_length:
        violations.append(f"exceeds {channel} length limit ({len(text)} > {max_length})")

    for required in config.get("required_phrases") or []:
        if str(required).lower() not in lowered:
            violations.append(f"missing required phrase: '{required}'")

    if not text.strip():
        violations.append("content is empty")

    # An unresolved placeholder means the model invented a merge field that the
    # renderer will silently blank — catch it before a customer sees the gap.
    if "{{" in text and "}}" not in text:
        violations.append("contains a malformed personalisation placeholder")

    return GuardrailReport(passed=not violations, violations=violations)

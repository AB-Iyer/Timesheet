"""Shared agent plumbing: tracing, metering and autonomy limits.

Covers the agent NFRs from Section 09 in one place so every agent inherits them:

* AR-NFR1 — every call is traced and audited under the agent's own principal.
* AR-NFR2 — agents run with the narrow `agent` role, so consent-gated data and
  the send path are out of reach.
* AR-NFR3 — `autonomy` decides whether an agent may act or only suggest.
* AR-NFR4 — every call meters credits and refuses once the org's cap is hit.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session

from agents.runtime import ollama
from packages.schema.models import Org
from packages.shared.audit import meter, record, usage_total
from packages.shared.auth import Principal, agent_principal
from packages.shared.config import get_settings
from packages.shared.errors import CreditLimitExceeded

logger = logging.getLogger("kalo.agents")

# AR-NFR3. Phase 1 ships every agent at `suggest` — Section 00 requires human
# approval before anything reaches a customer.
SUGGEST_ONLY = "suggest"
ACT_WITHIN_LIMITS = "act_within_limits"


@dataclass
class AgentContext:
    """Everything one agent invocation needs, plus the guardrails around it."""

    session: Session
    org_id: str
    agent_name: str
    requested_by: str
    autonomy: str = SUGGEST_ONLY

    @property
    def principal(self) -> Principal:
        return agent_principal(self.org_id, self.agent_name)

    def credit_limit(self) -> int:
        org = self.session.get(Org, self.org_id)
        if org is not None:
            configured = (org.settings or {}).get("agent_credit_limit")
            if isinstance(configured, int) and configured > 0:
                return configured
        return get_settings().default_agent_credit_limit

    def check_credits(self) -> None:
        used = usage_total(self.session, self.org_id, "agent_action")
        limit = self.credit_limit()
        if used >= limit:
            raise CreditLimitExceeded(
                f"agent credit limit reached ({used}/{limit})", used=used, limit=limit
            )

    def complete(
        self,
        *,
        task: str,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
        temperature: float = 0.2,
    ) -> ollama.Completion:
        """One traced, metered inference call."""
        self.check_credits()

        completion = ollama.get_client().complete(
            task=task,
            prompt=prompt,
            system=system,
            json_mode=json_mode,
            temperature=temperature,
        )

        meter(
            self.session,
            self.org_id,
            "agent_action",
            1,
            agent=self.agent_name,
            task=task,
            model=completion.model,
            tokens=completion.total_tokens,
        )
        # Stands in for the Langfuse span until the collector is wired up; the
        # fields are the ones Langfuse needs (Section 07).
        logger.info(
            "agent.inference",
            extra={
                "agent": self.agent_name,
                "org_id": self.org_id,
                "task": task,
                "model": completion.model,
                "tokens": completion.total_tokens,
                "requested_by": self.requested_by,
            },
        )
        return completion

    def audit(self, action: str, resource_type: str, resource_id: str | None = None, **details):
        return record(
            self.session,
            self.principal,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            requested_by=self.requested_by,
            **details,
        )

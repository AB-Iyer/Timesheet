"""Principals and role-based access control (FR-J1).

Keycloak issues identity in production (Section 06); this module owns the
authorisation decision that follows, so the permission matrix stays in one place
whichever identity provider is in front of it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from packages.shared.errors import PermissionDenied

# Permissions are `resource:action`. Roles map to permission sets; `*` widens to
# every action on a resource.
ROLE_PERMISSIONS: dict[str, set[str]] = {
    "owner": {"*"},
    "admin": {
        "profile:*",
        "event:*",
        "consent:*",
        "segment:*",
        "campaign:*",
        "journey:*",
        "message:*",
        "channel:*",
        "approval:*",
        "analytics:read",
        "audit:read",
        "agent:invoke",
    },
    "marketer": {
        "profile:read",
        "event:read",
        "consent:read",
        "segment:*",
        "campaign:*",
        "journey:*",
        "message:send",
        "message:read",
        "approval:decide",
        "analytics:read",
        "agent:invoke",
    },
    "analyst": {
        "profile:read",
        "event:read",
        "segment:read",
        "campaign:read",
        "journey:read",
        "message:read",
        "analytics:read",
    },
    # Machine principal for ingestion endpoints and SDK traffic.
    "service": {"profile:write", "profile:read", "event:write", "consent:write"},
    # Agents act under their own principal so audit records separate agent
    # actions from human ones (AR-NFR1). They may never approve their own work.
    "agent": {
        "profile:read",
        "event:read",
        "consent:read",
        "segment:read",
        "segment:write",
        "campaign:write",
        "campaign:read",
        "journey:write",
        "journey:read",
        "analytics:read",
    },
}

ROLES = frozenset(ROLE_PERMISSIONS)


@dataclass(frozen=True)
class Principal:
    """Who is acting. Every write path takes one."""

    org_id: str
    actor_id: str
    role: str
    actor_type: str = "user"  # "user" | "service" | "agent"

    @property
    def is_agent(self) -> bool:
        return self.actor_type == "agent"

    def permissions(self) -> set[str]:
        return ROLE_PERMISSIONS.get(self.role, set())

    def has(self, permission: str) -> bool:
        granted = self.permissions()
        if "*" in granted or permission in granted:
            return True
        resource = permission.split(":", 1)[0]
        return f"{resource}:*" in granted

    def require(self, permission: str) -> None:
        if not self.has(permission):
            raise PermissionDenied(
                f"role '{self.role}' lacks permission '{permission}'",
                role=self.role,
                permission=permission,
            )


def hash_api_key(raw_key: str) -> str:
    """API keys are stored hashed; the plaintext is shown once at creation."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def agent_principal(org_id: str, agent_name: str) -> Principal:
    """Principal an agent runs as. Kept narrow on purpose: agents draft, humans
    approve (FR-J3), so no agent role carries `message:send`."""
    return Principal(
        org_id=org_id, actor_id=f"agent:{agent_name}", role="agent", actor_type="agent"
    )

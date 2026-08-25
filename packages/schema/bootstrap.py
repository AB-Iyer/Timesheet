"""Schema creation and org provisioning.

`create_all` is the dev/test path. Production uses the Alembic migrations in
`packages/schema/migrations` (Section 13: versioned and reversible).
"""

from __future__ import annotations

import secrets

from sqlalchemy.orm import Session

from packages.schema import models  # noqa: F401  (registers mappers on Base)
from packages.shared.auth import hash_api_key
from packages.shared.config import get_settings
from packages.shared.db import Base, get_engine
from packages.shared.ids import new_id


def create_all() -> None:
    Base.metadata.create_all(bind=get_engine())


def drop_all() -> None:
    Base.metadata.drop_all(bind=get_engine())


def create_org(session: Session, name: str, region: str | None = None) -> models.Org:
    org = models.Org(
        id=new_id("org"),
        name=name,
        region=region or get_settings().data_region,
        settings={},
    )
    session.add(org)
    session.flush()
    return org


def create_user(
    session: Session, org_id: str, email: str, role: str = "marketer"
) -> tuple[models.User, str]:
    """Create a user and return it with its plaintext API key.

    The plaintext is returned once and never stored (NFR-4).
    """
    raw_key = f"kalo_{secrets.token_urlsafe(32)}"
    user = models.User(
        id=new_id("usr"),
        org_id=org_id,
        email=email,
        role=role,
        api_key_hash=hash_api_key(raw_key),
    )
    session.add(user)
    session.flush()
    return user, raw_key

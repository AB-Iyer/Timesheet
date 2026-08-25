"""Request-scoped dependencies: database session and authenticated principal."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy import select
from sqlalchemy.orm import Session

from packages.schema.models import User
from packages.shared.auth import Principal, hash_api_key
from packages.shared.db import get_session_factory
from packages.shared.errors import Unauthenticated


def get_db() -> Iterator[Session]:
    """One transaction per request: commit on success, roll back on error."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


DbSession = Annotated[Session, Depends(get_db)]


def get_principal(
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    """Resolve `Authorization: Bearer <api-key>` to a principal.

    Keycloak fronts this in production (Section 06); the API-key path stays for
    server-to-server ingestion, which is how SDKs and connectors authenticate.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise Unauthenticated("missing bearer token")

    raw_key = authorization.split(" ", 1)[1].strip()
    if not raw_key:
        raise Unauthenticated("missing bearer token")

    user = session.scalars(
        select(User).where(User.api_key_hash == hash_api_key(raw_key))
    ).first()
    if user is None or not user.active:
        raise Unauthenticated("invalid or inactive API key")

    return Principal(
        org_id=user.org_id,
        actor_id=user.id,
        role=user.role,
        actor_type="service" if user.role == "service" else "user",
    )


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]

"""Shared fixtures.

Every test gets a fresh in-memory database, a clean adapter outbox and a stubbed
LLM, so the suite runs with no Postgres, no MTA and no GPU in the loop.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from agents.runtime import ollama
from packages.schema import bootstrap
from packages.shared import config, db
from packages.shared.auth import Principal
from services.channels import registry


@pytest.fixture
def settings():
    config.override_settings(
        database_url="sqlite+pysqlite:///:memory:",
        environment="test",
        email_provider="console",
        sms_provider="console",
        whatsapp_provider="console",
    )
    yield config.get_settings()
    config.reset_settings()


@pytest.fixture
def session(settings):
    db.reset_engine()
    bootstrap.create_all()
    registry.reset()
    ollama.set_client(ollama.StubLLM())

    factory = db.get_session_factory()
    sess = factory()
    try:
        yield sess
        sess.commit()
    finally:
        sess.close()
        ollama.set_client(None)
        db.reset_engine()


@pytest.fixture
def org(session):
    return bootstrap.create_org(session, "Acme Retail")


@pytest.fixture
def admin(org) -> Principal:
    return Principal(org_id=org.id, actor_id="usr_admin", role="admin")


@pytest.fixture
def marketer(org) -> Principal:
    return Principal(org_id=org.id, actor_id="usr_meera", role="marketer")


@pytest.fixture
def analyst(org) -> Principal:
    return Principal(org_id=org.id, actor_id="usr_rohan", role="analyst")


@pytest.fixture
def outbox():
    """Messages the console adapter accepted."""
    return registry.console_adapter.outbox


@pytest.fixture
def stub_llm():
    """Install a scripted LLM and hand it back for assertions."""

    def _install(responses: dict[str, object], default: str = "") -> ollama.StubLLM:
        encoded = {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in responses.items()
        }
        client = ollama.StubLLM(encoded, default=default)
        ollama.set_client(client)
        return client

    return _install


@pytest.fixture
def api(session, org):
    """TestClient plus a ready-made API key per role (FR-J6, FR-J1)."""
    from apps.api.deps import get_db
    from apps.api.main import create_app

    keys: dict[str, str] = {}
    for role in ("admin", "marketer", "analyst"):
        _, raw = bootstrap.create_user(session, org.id, f"{role}@acme.test", role)
        keys[role] = raw
    session.commit()

    app = create_app()

    def _session_override():
        # Reuse the fixture session so tests can assert on the same in-memory
        # database the requests wrote to.
        yield session

    app.dependency_overrides[get_db] = _session_override

    with TestClient(app) as client:
        client.keys = keys  # type: ignore[attr-defined]
        client.auth_as = lambda role: {"Authorization": f"Bearer {keys[role]}"}  # type: ignore[attr-defined]
        yield client

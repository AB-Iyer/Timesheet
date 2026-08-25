"""FastAPI application (FR-J6).

Built as a modular monolith per decision D-5: one process, but module boundaries
that match Section 08 so extracting a service later is a packaging change rather
than a redesign.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from apps.api.routers import (
    admin,
    agents,
    analytics,
    campaigns,
    cdp,
    consent,
    journeys,
    messages,
    segments,
)
from packages.shared.config import get_settings
from packages.shared.errors import KaloError

logging.basicConfig(level=logging.INFO)

DESCRIPTION = """
KALO Engage — agentic marketing platform (Phase 1 MVP).

Unified customer data, natural-language audiences, cross-channel journeys and
AI agents that draft campaigns for human approval.

Two invariants hold across every endpoint:

* **Consent is enforced at send time.** No message reaches a provider without a
  granted consent record for that channel and purpose.
* **Agent output requires human approval** before anything is sent.
"""


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="KALO Engage API",
        version="0.1.0",
        description=DESCRIPTION,
    )

    @app.exception_handler(KaloError)
    async def handle_domain_error(_: Request, exc: KaloError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.get("/health", tags=["ops"])
    def health() -> dict:
        return {
            "status": "ok",
            "environment": settings.environment,
            # NFR-6: surfaced so residency is verifiable from outside.
            "region": settings.data_region,
            "ai_runtime": "ollama",
            "models": settings.model_registry,
        }

    for router in (
        cdp.router,
        consent.router,
        segments.router,
        journeys.router,
        campaigns.router,
        messages.router,
        agents.router,
        analytics.router,
        admin.router,
    ):
        app.include_router(router)

    return app


app = create_app()

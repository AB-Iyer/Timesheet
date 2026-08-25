"""Journey worker.

Advances every due journey run on a fixed interval. Phase 1 keeps this as a
plain loop over `journey_runs`; the same `engine.tick` call becomes a Temporal
worker when durable timers move off the database (Section 06).

    python -m apps.api.worker --interval 10
"""

from __future__ import annotations

import argparse
import logging
import signal
import time

from sqlalchemy import select

from packages.schema.models import Org
from packages.shared.auth import Principal
from packages.shared.db import session_scope

logger = logging.getLogger("kalo.worker")

_running = True


def _stop(*_args: object) -> None:
    global _running
    _running = False
    logger.info("shutdown requested; finishing the current pass")


def run_once() -> dict[str, int]:
    """One pass across every org. Returns totals for logging."""
    from services.journeys import engine

    totals = {"orgs": 0, "examined": 0, "advanced": 0}
    with session_scope() as session:
        org_ids = session.scalars(select(Org.id)).all()

    for org_id in org_ids:
        # A separate transaction per org so one bad tenant cannot stall the rest.
        try:
            with session_scope() as session:
                principal = Principal(
                    org_id=org_id, actor_id="worker", role="admin", actor_type="service"
                )
                result = engine.tick(session, principal)
            totals["orgs"] += 1
            totals["examined"] += result["examined"]
            totals["advanced"] += result["advanced"]
        except Exception:  # noqa: BLE001 - keep the worker alive
            logger.exception("journey tick failed for org %s", org_id)

    return totals


def main() -> None:
    parser = argparse.ArgumentParser(description="KALO Engage journey worker")
    parser.add_argument("--interval", type=float, default=10.0, help="seconds between passes")
    parser.add_argument("--once", action="store_true", help="run a single pass and exit")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    if args.once:
        logger.info("tick %s", run_once())
        return

    logger.info("journey worker started (interval=%ss)", args.interval)
    while _running:
        totals = run_once()
        if totals["advanced"]:
            logger.info("tick %s", totals)
        time.sleep(args.interval)

    logger.info("journey worker stopped")


if __name__ == "__main__":
    main()

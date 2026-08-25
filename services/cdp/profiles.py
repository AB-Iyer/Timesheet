"""Unified profile read model (FR-A4) and computed traits (FR-A7)."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from packages.schema.models import Consent, Event, Identity, Profile
from packages.shared.db import utcnow
from packages.shared.errors import NotFound
from services.cdp import identity as identity_svc

RECENT_EVENT_LIMIT = 50


def get_profile(session: Session, org_id: str, profile_id: str) -> Profile:
    profile = identity_svc.active_profile(session, org_id, profile_id)
    if profile is None:
        raise NotFound(f"profile not found: {profile_id}", profile_id=profile_id)
    return profile


def unified_view(session: Session, org_id: str, profile_id: str) -> dict:
    """Attributes, identifiers, consent state, computed traits and recent events
    in one payload — the single customer view the product is built around."""
    profile = get_profile(session, org_id, profile_id)

    identities = session.scalars(
        select(Identity).where(Identity.profile_id == profile.id)
    ).all()

    events = session.scalars(
        select(Event)
        .where(Event.profile_id == profile.id)
        .order_by(Event.occurred_at.desc())
        .limit(RECENT_EVENT_LIMIT)
    ).all()

    consents = session.scalars(
        select(Consent)
        .where(Consent.profile_id == profile.id)
        .order_by(Consent.recorded_at.asc())
    ).all()
    # Newest row per (channel, purpose) wins — see Consent's docstring.
    consent_state: dict[str, dict] = {}
    for row in consents:
        consent_state[f"{row.channel}:{row.purpose}"] = {
            "channel": row.channel,
            "purpose": row.purpose,
            "status": row.status,
            "source": row.source,
            "recorded_at": row.recorded_at.isoformat(),
        }

    return {
        "id": profile.id,
        "org_id": profile.org_id,
        "attributes": profile.attributes or {},
        "traits": profile.traits or {},
        "identities": [{"type": i.type, "value": i.value} for i in identities],
        "consent": list(consent_state.values()),
        "recent_events": [
            {
                "name": e.name,
                "properties": e.properties,
                "occurred_at": e.occurred_at.isoformat(),
            }
            for e in events
        ],
        "created_at": profile.created_at.isoformat(),
        "updated_at": profile.updated_at.isoformat(),
    }


def recompute_traits(session: Session, org_id: str, profile_id: str) -> dict:
    """Derive traits from event history (FR-A7).

    Deliberately simple and deterministic in Phase 1: these feed the segment
    builder, so they have to be explainable to a marketer.
    """
    profile = get_profile(session, org_id, profile_id)

    total_events, last_seen = session.execute(
        select(func.count(Event.id), func.max(Event.occurred_at)).where(
            Event.profile_id == profile.id
        )
    ).one()

    purchases = session.execute(
        select(func.count(Event.id), func.max(Event.occurred_at)).where(
            Event.profile_id == profile.id, Event.name == "purchase"
        )
    ).one()

    revenue_minor = 0
    for props in session.scalars(
        select(Event.properties).where(
            Event.profile_id == profile.id, Event.name == "purchase"
        )
    ).all():
        value = (props or {}).get("value_minor", 0)
        if isinstance(value, (int, float)):
            revenue_minor += int(value)

    traits = {
        "event_count": int(total_events or 0),
        "last_seen_at": last_seen.isoformat() if last_seen else None,
        "purchase_count": int(purchases[0] or 0),
        "last_purchase_at": purchases[1].isoformat() if purchases[1] else None,
        "lifetime_value_minor": revenue_minor,
        "computed_at": utcnow().isoformat(),
    }
    profile.traits = traits
    session.flush()
    return traits

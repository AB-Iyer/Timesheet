"""Campaign analytics and attributed revenue (FR-H1, FR-H4).

Phase 1 reads from Postgres. The queries are written as aggregates over
`messages` and `conversions` so the same shapes move to ClickHouse (Section 06)
when event volume needs it, without the API contract changing.

Attribution is last-touch inside a configurable window — the simplest model that
answers "which campaign drove this revenue". FR-H3 (multi-touch) is Phase 4 and
replaces `attribute_conversion`, not the reporting around it.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from packages.schema.models import Campaign, Conversion, Message
from packages.shared.db import utcnow
from packages.shared.ids import new_id

DEFAULT_ATTRIBUTION_WINDOW_DAYS = 7

# Statuses that mean the message actually went out. `suppressed` is excluded so
# consent blocks never inflate the denominator of an open or click rate.
DELIVERABLE_STATUSES = ("sent", "delivered", "bounced")


def _rate(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def record_conversion(
    session: Session,
    org_id: str,
    profile_id: str,
    value_minor: int,
    currency: str = "INR",
    campaign_id: str | None = None,
    occurred_at=None,
) -> Conversion:
    """Record revenue and attribute it to a campaign."""
    when = occurred_at or utcnow()
    if campaign_id is None:
        campaign_id = attribute_conversion(session, org_id, profile_id, when)

    conversion = Conversion(
        id=new_id("cnv"),
        org_id=org_id,
        profile_id=profile_id,
        campaign_id=campaign_id,
        value_minor=int(value_minor),
        currency=currency,
        occurred_at=when,
    )
    session.add(conversion)
    session.flush()
    return conversion


def attribute_conversion(
    session: Session,
    org_id: str,
    profile_id: str,
    occurred_at,
    window_days: int = DEFAULT_ATTRIBUTION_WINDOW_DAYS,
) -> str | None:
    """Last campaign message this contact received before converting."""
    window_start = occurred_at - timedelta(days=window_days)
    row = session.execute(
        select(Message.campaign_id, Message.id)
        .where(
            Message.org_id == org_id,
            Message.profile_id == profile_id,
            Message.campaign_id.is_not(None),
            Message.status.in_(DELIVERABLE_STATUSES),
            Message.sent_at.is_not(None),
            Message.sent_at <= occurred_at,
            Message.sent_at >= window_start,
        )
        .order_by(Message.sent_at.desc())
        .limit(1)
    ).first()
    return row[0] if row else None


def campaign_performance(session: Session, org_id: str, campaign_id: str) -> dict:
    """Sends, engagement and attributed revenue for one campaign."""
    counts = dict(
        session.execute(
            select(Message.status, func.count(Message.id))
            .where(Message.org_id == org_id, Message.campaign_id == campaign_id)
            .group_by(Message.status)
        ).all()
    )

    delivered_base = sum(counts.get(s, 0) for s in DELIVERABLE_STATUSES)
    opens = (
        session.scalar(
            select(func.count(Message.id)).where(
                Message.org_id == org_id,
                Message.campaign_id == campaign_id,
                Message.opened_at.is_not(None),
            )
        )
        or 0
    )
    clicks = (
        session.scalar(
            select(func.count(Message.id)).where(
                Message.org_id == org_id,
                Message.campaign_id == campaign_id,
                Message.clicked_at.is_not(None),
            )
        )
        or 0
    )

    conversion_count, revenue_minor = session.execute(
        select(func.count(Conversion.id), func.coalesce(func.sum(Conversion.value_minor), 0)).where(
            Conversion.org_id == org_id, Conversion.campaign_id == campaign_id
        )
    ).one()

    campaign = session.get(Campaign, campaign_id)
    return {
        "campaign_id": campaign_id,
        "campaign_name": campaign.name if campaign else None,
        "status": campaign.status if campaign else None,
        "messages": {
            "total": sum(counts.values()),
            "sent": counts.get("sent", 0),
            "delivered": counts.get("delivered", 0),
            "bounced": counts.get("bounced", 0),
            "failed": counts.get("failed", 0),
            "queued": counts.get("queued", 0),
            # Surfacing consent blocks is the point: a marketer needs to see
            # reach lost to consent, not have it hidden in a failure bucket.
            "suppressed": counts.get("suppressed", 0),
        },
        "engagement": {
            "opens": int(opens),
            "clicks": int(clicks),
            "open_rate": _rate(int(opens), delivered_base),
            "click_rate": _rate(int(clicks), delivered_base),
        },
        "revenue": {
            "conversions": int(conversion_count or 0),
            "attributed_revenue_minor": int(revenue_minor or 0),
            "currency": "INR",
            "conversion_rate": _rate(int(conversion_count or 0), delivered_base),
            "revenue_per_message_minor": (
                round(int(revenue_minor or 0) / delivered_base, 2) if delivered_base else 0.0
            ),
        },
    }


def channel_breakdown(session: Session, org_id: str, campaign_id: str | None = None) -> list[dict]:
    query = select(
        Message.channel,
        func.count(Message.id),
        func.sum(case((Message.opened_at.is_not(None), 1), else_=0)),
        func.sum(case((Message.clicked_at.is_not(None), 1), else_=0)),
    ).where(Message.org_id == org_id, Message.status.in_(DELIVERABLE_STATUSES))
    if campaign_id:
        query = query.where(Message.campaign_id == campaign_id)

    rows = session.execute(query.group_by(Message.channel)).all()
    return [
        {
            "channel": channel,
            "delivered": int(total or 0),
            "opens": int(opens or 0),
            "clicks": int(clicks or 0),
            "open_rate": _rate(int(opens or 0), int(total or 0)),
            "click_rate": _rate(int(clicks or 0), int(total or 0)),
        }
        for channel, total, opens, clicks in rows
    ]


def overview(session: Session, org_id: str) -> dict:
    """Dashboard summary across every campaign (FR-H1)."""
    campaigns = session.scalars(
        select(Campaign).where(Campaign.org_id == org_id).order_by(Campaign.created_at.desc())
    ).all()

    per_campaign = [campaign_performance(session, org_id, c.id) for c in campaigns]
    total_revenue = sum(c["revenue"]["attributed_revenue_minor"] for c in per_campaign)
    total_sent = sum(c["messages"]["sent"] + c["messages"]["delivered"] for c in per_campaign)
    total_suppressed = sum(c["messages"]["suppressed"] for c in per_campaign)

    return {
        "campaigns": per_campaign,
        "totals": {
            "campaigns": len(campaigns),
            "messages_delivered": total_sent,
            "messages_suppressed": total_suppressed,
            "attributed_revenue_minor": total_revenue,
            "currency": "INR",
        },
        "channels": channel_breakdown(session, org_id),
    }

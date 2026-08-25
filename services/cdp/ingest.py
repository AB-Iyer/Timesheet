"""Ingestion (FR-A1, FR-A2).

One code path serves every source — SDK, webhook, batch CSV, CRM connector — so
a new connector only has to produce `IngestRecord`s. Each record is resolved to a
profile before its event is written, which is what makes the profile reflect new
data in near-real-time (FR-A4).
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.orm import Session

from packages.schema.models import Event
from packages.shared.audit import record
from packages.shared.auth import Principal
from packages.shared.db import utcnow
from packages.shared.errors import ValidationFailed
from packages.shared.ids import new_id
from services.cdp import identity as identity_svc

# Connector name -> how its column names map onto the unified schema (FR-A2).
# Adding a connector is a config entry, not a code change.
CONNECTOR_MAPPINGS: dict[str, dict[str, str]] = {
    "generic_csv": {},
    "ecommerce": {
        "customer_email": "email",
        "customer_phone": "phone",
        "first_name": "first_name",
        "last_name": "last_name",
        "total_orders": "orders_count",
        "total_spent": "lifetime_value",
    },
    "crm": {
        "Email": "email",
        "Phone": "phone",
        "FirstName": "first_name",
        "LastName": "last_name",
        "LeadSource": "source",
    },
    "whatsapp": {"wa_id": "phone", "profile_name": "first_name"},
}


@dataclass
class IngestRecord:
    identifiers: dict[str, str]
    attributes: dict = field(default_factory=dict)
    event_name: str | None = None
    event_properties: dict = field(default_factory=dict)
    occurred_at: datetime | None = None


@dataclass
class IngestResult:
    profiles_created: int = 0
    profiles_updated: int = 0
    profiles_merged: int = 0
    events_written: int = 0
    errors: list[str] = field(default_factory=list)
    profile_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "profiles_created": self.profiles_created,
            "profiles_updated": self.profiles_updated,
            "profiles_merged": self.profiles_merged,
            "events_written": self.events_written,
            "errors": self.errors,
        }


def ingest(
    session: Session,
    principal: Principal,
    records: list[IngestRecord],
    source: str = "api",
) -> IngestResult:
    principal.require("profile:write")
    if any(r.event_name for r in records):
        principal.require("event:write")
    result = IngestResult()

    for index, rec in enumerate(records):
        try:
            resolution = identity_svc.resolve(
                session, principal.org_id, rec.identifiers, rec.attributes
            )
        except ValidationFailed as exc:
            # One bad row must not reject the batch — report it and continue.
            result.errors.append(f"record {index}: {exc.message}")
            continue

        if resolution.created:
            result.profiles_created += 1
        else:
            result.profiles_updated += 1
        result.profiles_merged += len(resolution.merged_profile_ids)
        result.profile_ids.append(resolution.profile.id)

        if rec.event_name:
            session.add(
                Event(
                    id=new_id("evt"),
                    org_id=principal.org_id,
                    profile_id=resolution.profile.id,
                    name=rec.event_name,
                    properties=rec.event_properties or {},
                    source=source,
                    occurred_at=rec.occurred_at or utcnow(),
                    received_at=utcnow(),
                )
            )
            result.events_written += 1

    session.flush()
    record(
        session,
        principal,
        action="cdp.ingest",
        resource_type="profile",
        source=source,
        **result.as_dict(),
    )
    return result


def records_from_csv(
    content: str, connector: str = "generic_csv", event_name: str | None = None
) -> list[IngestRecord]:
    """Parse a CSV upload into ingest records (FR-A1).

    Columns named `email`/`phone`/`device` (after connector mapping) become
    identifiers; everything else becomes a profile attribute.
    """
    mapping = CONNECTOR_MAPPINGS.get(connector)
    if mapping is None:
        raise ValidationFailed(f"unknown connector: {connector}", connector=connector)

    reader = csv.DictReader(io.StringIO(content))
    if not reader.fieldnames:
        raise ValidationFailed("CSV has no header row")

    records: list[IngestRecord] = []
    for row in reader:
        identifiers: dict[str, str] = {}
        attributes: dict = {}
        for raw_key, raw_value in row.items():
            if raw_key is None or raw_value is None or str(raw_value).strip() == "":
                continue
            key = mapping.get(raw_key, raw_key).strip()
            value = str(raw_value).strip()
            if key in identity_svc.IDENTITY_TYPES:
                identifiers[key] = value
            else:
                attributes[key] = value
        if not identifiers:
            continue
        records.append(
            IngestRecord(
                identifiers=identifiers, attributes=attributes, event_name=event_name
            )
        )
    return records

"""Module B endpoints — segments (FR-B1, FR-B4)."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from apps.api.deps import CurrentPrincipal, DbSession
from services.segmentation import service as segment_svc

router = APIRouter(prefix="/v1/segments", tags=["segments"])


class SegmentIn(BaseModel):
    name: str
    definition: dict
    description: str | None = None


class PreviewIn(BaseModel):
    definition: dict


def _serialise(segment) -> dict:
    return {
        "id": segment.id,
        "name": segment.name,
        "description": segment.description,
        "definition": segment.definition,
        "origin": segment.origin,
        "status": segment.status,
        "last_count": segment.last_count,
        "created_by": segment.created_by,
        "created_at": segment.created_at.isoformat(),
    }


@router.post("/preview")
def preview(body: PreviewIn, session: DbSession, principal: CurrentPrincipal) -> dict:
    """Count and sample a definition without saving it (FR-B1)."""
    principal.require("segment:read")
    return segment_svc.preview(session, principal.org_id, body.definition)


@router.post("")
def create_segment(
    body: SegmentIn, session: DbSession, principal: CurrentPrincipal
) -> dict:
    segment = segment_svc.create(
        session, principal, body.name, body.definition, body.description
    )
    return _serialise(segment)


@router.get("")
def list_segments(session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("segment:read")
    return {
        "segments": [
            _serialise(s) for s in segment_svc.list_segments(session, principal.org_id)
        ]
    }


@router.get("/{segment_id}")
def get_segment(segment_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("segment:read")
    return _serialise(segment_svc.get(session, principal.org_id, segment_id))


@router.post("/{segment_id}/activate")
def activate(segment_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    """Confirm a draft segment — the human step behind FR-B2."""
    return _serialise(segment_svc.activate(session, principal, segment_id))


@router.post("/{segment_id}/materialise")
def materialise(segment_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    count = segment_svc.materialise(session, principal, segment_id)
    return {"segment_id": segment_id, "count": count}


@router.get("/{segment_id}/members")
def members(segment_id: str, session: DbSession, principal: CurrentPrincipal) -> dict:
    principal.require("segment:read")
    ids = segment_svc.member_ids(session, principal.org_id, segment_id)
    return {"segment_id": segment_id, "count": len(ids), "profile_ids": ids}

"""Append-only audit trail recording."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import AuditEvent
from app.observability import correlation_id_var

# Keys that must never land in audit details.
_FORBIDDEN_DETAIL_KEYS = {"api_key", "x-api-key", "authorization", "password", "secret"}


def record(
    db: Session,
    *,
    entity_type: str,
    entity_id: int,
    event_type: str,
    previous_state: str | None = None,
    new_state: str | None = None,
    origin: str = "api",
    correlation_id: str | None = None,
    details: dict | None = None,
) -> AuditEvent:
    safe_details = {
        k: v
        for k, v in (details or {}).items()
        if k.lower() not in _FORBIDDEN_DETAIL_KEYS
    }
    event = AuditEvent(
        entity_type=entity_type,
        entity_id=entity_id,
        event_type=event_type,
        previous_state=previous_state,
        new_state=new_state,
        origin=origin,
        correlation_id=correlation_id or correlation_id_var.get(),
        details=safe_details,
    )
    db.add(event)
    return event

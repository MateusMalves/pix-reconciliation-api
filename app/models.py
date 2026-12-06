from __future__ import annotations

import enum
from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.schema import DDL

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class ChargeStatus(enum.StrEnum):
    PENDING = "pending"
    PAID = "paid"
    DIVERGENT = "divergent"
    CANCELLED = "cancelled"


class PaymentStatus(enum.StrEnum):
    MATCHED = "matched"
    DIVERGENT = "divergent"
    UNMATCHED = "unmatched"
    DUPLICATE = "duplicate"


class Charge(Base):
    """An expected charge (what we expect to receive via Pix)."""

    __tablename__ = "charges"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_charges_amount_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # Business identifier, analogous to a Pix txid. Unique by design.
    external_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    payer_reference: Mapped[str] = mapped_column(String(120), index=True)
    # Money is stored as integer cents everywhere. Never float.
    amount_cents: Mapped[int] = mapped_column(Integer)
    due_date: Mapped[date] = mapped_column(Date)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[ChargeStatus] = mapped_column(
        Enum(ChargeStatus), default=ChargeStatus.PENDING, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )

    payments: Mapped[list[Payment]] = relationship(back_populates="charge")


class Payment(Base):
    """A received Pix payment, ingested through the (simulated) API."""

    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_payments_amount_positive"),
        # divergence_cents is signed (paid - expected); only its presence
        # is constrained: matched payments carry exactly 0.
        CheckConstraint(
            "status != 'MATCHED' OR divergence_cents = 0",
            name="ck_payments_matched_zero_divergence",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # Pix end-to-end identifier. Unique: the same Pix cannot be ingested twice
    # under a different idempotency key either.
    end_to_end_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # External id of the charge the payer referenced (txid-like), if any.
    charge_external_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    payer_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    paid_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[PaymentStatus] = mapped_column(
        Enum(PaymentStatus), default=PaymentStatus.UNMATCHED, index=True
    )
    divergence_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Machine-readable reason for divergent/duplicate outcomes, e.g.
    # "amount_mismatch", "payer_mismatch", "already_settled".
    status_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Idempotency: replaying the same key + same payload returns the original
    # payment; the same key with a different payload is a 409 conflict.
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )

    charge_id: Mapped[int | None] = mapped_column(
        ForeignKey("charges.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    charge: Mapped[Charge | None] = relationship(back_populates="payments")


class AuditEvent(Base):
    """Append-only audit trail. Rows are never updated or deleted by the
    application (mapper events below enforce it); corrections are new
    events, so history survives later state changes."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(32), index=True)
    entity_id: Mapped[int] = mapped_column(Integer, index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    previous_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    new_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Where the operation came from: api, reconciliation_run, manual, seed.
    origin: Mapped[str] = mapped_column(String(32), default="api")
    correlation_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    # Structured context; never secrets, API keys or payer payloads.
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


@event.listens_for(AuditEvent, "before_update")
def _audit_immutable_update(_mapper, _connection, _target):
    raise ValueError("audit events are immutable")


@event.listens_for(AuditEvent, "before_delete")
def _audit_immutable_delete(_mapper, _connection, _target):
    raise ValueError("audit events are immutable")


# Database-level immutability: mapper events above do not fire for bulk
# SQL (db.execute(update(AuditEvent)) / delete(...)), so triggers block
# UPDATE/DELETE in the database itself. Migration 0003 installs the
# same triggers for migration-managed schemas; these after_create DDL
# listeners cover metadata create_all (SQLite local/tests, PG tests).
event.listen(
    AuditEvent.__table__,
    "after_create",
    DDL(
        "CREATE TRIGGER audit_events_immutable_update "
        "BEFORE UPDATE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit events are immutable'); END"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    AuditEvent.__table__,
    "after_create",
    DDL(
        "CREATE TRIGGER audit_events_immutable_delete "
        "BEFORE DELETE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit events are immutable'); END"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    AuditEvent.__table__,
    "after_create",
    DDL(
        "CREATE OR REPLACE FUNCTION audit_events_immutable() "
        "RETURNS trigger AS $$ BEGIN "
        "RAISE EXCEPTION 'audit events are immutable'; END; $$ "
        "LANGUAGE plpgsql"
    ).execute_if(dialect="postgresql"),
)
event.listen(
    AuditEvent.__table__,
    "after_create",
    DDL(
        "CREATE TRIGGER audit_events_immutable "
        "BEFORE UPDATE OR DELETE ON audit_events "
        "FOR EACH ROW EXECUTE FUNCTION audit_events_immutable()"
    ).execute_if(dialect="postgresql"),
)

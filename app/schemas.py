from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")


class ChargeCreate(BaseModel):
    external_id: str = Field(min_length=3, max_length=64)
    payer_reference: str = Field(min_length=1, max_length=120)
    amount_cents: int = Field(gt=0, description="Amount in integer cents (BRL)")
    due_date: date
    description: str | None = Field(default=None, max_length=500)

    @field_validator("external_id")
    @classmethod
    def validate_external_id(cls, value: str) -> str:
        if not EXTERNAL_ID_RE.match(value):
            raise ValueError(
                "external_id must be 3-64 chars: letters, digits, '.', '_' or '-'"
            )
        return value

    @field_validator("payer_reference")
    @classmethod
    def strip_payer(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("payer_reference must not be blank")
        return value


def _require_utc(value: datetime) -> datetime:
    """Require a timezone-aware timestamp; normalize to UTC."""
    if value.tzinfo is None:
        raise ValueError("timestamp must include a timezone offset")
    return value.astimezone(UTC)


def _as_utc(value: datetime) -> datetime:
    """Output normalization: SQLite drops tzinfo, stored values are UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class ChargeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    external_id: str
    payer_reference: str
    amount_cents: int
    due_date: date
    description: str | None
    status: str
    created_at: datetime

    _created_utc = field_validator("created_at", mode="after")(
        classmethod(lambda cls, v: _as_utc(v))
    )


class PaymentCreate(BaseModel):
    end_to_end_id: str = Field(min_length=8, max_length=64)
    charge_external_id: str | None = Field(default=None, max_length=64)
    payer_reference: str | None = Field(default=None, max_length=120)
    amount_cents: int = Field(gt=0, description="Amount in integer cents (BRL)")
    paid_at: datetime

    @field_validator("paid_at")
    @classmethod
    def validate_paid_at(cls, value: datetime) -> datetime:
        return _require_utc(value)

    @field_validator("end_to_end_id")
    @classmethod
    def validate_e2e(cls, value: str) -> str:
        if not EXTERNAL_ID_RE.match(value):
            raise ValueError(
                "end_to_end_id must be 8-64 chars: letters, digits, '.', '_' or '-'"
            )
        return value


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    end_to_end_id: str
    charge_external_id: str | None
    payer_reference: str | None
    amount_cents: int
    paid_at: datetime
    status: str
    divergence_cents: int | None
    status_reason: str | None
    charge_id: int | None
    created_at: datetime

    _paid_utc = field_validator("paid_at", mode="after")(
        classmethod(lambda cls, v: _as_utc(v))
    )
    _created_utc = field_validator("created_at", mode="after")(
        classmethod(lambda cls, v: _as_utc(v))
    )


class Page(BaseModel):
    items: list
    total: int
    limit: int
    offset: int


class StatusTotals(BaseModel):
    count: int
    amount_cents: int


class ReconciliationReport(BaseModel):
    charges_by_status: dict[str, StatusTotals]
    payments_by_status: dict[str, StatusTotals]
    expected_cents: int
    matched_cents: int
    # Backwards-compatible alias of divergent_payment_volume_cents:
    # total amount (absolute, >= 0) of payments in divergent status.
    divergent_cents: int
    divergent_payment_volume_cents: int
    # Signed sum of (paid - expected) over divergent payments.
    divergent_difference_cents: int
    # Absolute sum of |paid - expected| over divergent payments.
    divergent_difference_abs_cents: int
    unmatched_cents: int
    pending_cents: int
    # matched charges / all non-cancelled charges, 0.0-1.0
    reconciliation_rate: float


class ReconciliationRunResult(BaseModel):
    examined_unmatched: int
    newly_matched: int
    newly_divergent: int
    newly_duplicate: int = 0
    newly_ambiguous: int = 0
    still_unmatched: int


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    entity_type: str
    entity_id: int
    event_type: str
    previous_state: str | None
    new_state: str | None
    origin: str
    correlation_id: str | None
    details: dict
    created_at: datetime

    _created_utc = field_validator("created_at", mode="after")(
        classmethod(lambda cls, v: _as_utc(v))
    )


class ManualResolutionIn(BaseModel):
    action: Literal["assign", "accept_divergence", "reject", "reopen"]
    charge_external_id: str | None = Field(default=None, max_length=64)
    justification: str = Field(min_length=3, max_length=500)

    @field_validator("justification")
    @classmethod
    def strip_justification(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("justification is required")
        return value

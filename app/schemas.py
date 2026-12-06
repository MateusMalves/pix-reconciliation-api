from __future__ import annotations

import re
from datetime import date, datetime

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


class PaymentCreate(BaseModel):
    end_to_end_id: str = Field(min_length=8, max_length=64)
    charge_external_id: str | None = Field(default=None, max_length=64)
    payer_reference: str | None = Field(default=None, max_length=120)
    amount_cents: int = Field(gt=0, description="Amount in integer cents (BRL)")
    paid_at: datetime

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
    charge_id: int | None
    created_at: datetime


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
    divergent_cents: int
    unmatched_cents: int
    pending_cents: int
    # matched charges / all non-cancelled charges, 0.0-1.0
    reconciliation_rate: float


class ReconciliationRunResult(BaseModel):
    examined_unmatched: int
    newly_matched: int
    newly_divergent: int
    still_unmatched: int

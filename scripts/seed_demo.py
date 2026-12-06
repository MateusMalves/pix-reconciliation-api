"""Seed fictional demo data through the service layer.

Usage: python -m scripts.seed_demo
All names/values are fictional. Safe to re-run: existing external ids and
idempotency keys are skipped via the API's own conflict/idempotency rules.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from app import services
from app.database import SessionLocal, init_db
from app.errors import ApiError
from app.schemas import ChargeCreate, PaymentCreate

CHARGES = [
    ChargeCreate(
        external_id="demo-charge-001",
        payer_reference="cliente-ficticio-001",
        amount_cents=15000,
        due_date=date(2026, 12, 10),
        description="Demo charge (fictional)",
    ),
    ChargeCreate(
        external_id="demo-charge-002",
        payer_reference="cliente-ficticio-002",
        amount_cents=8990,
        due_date=date(2026, 12, 10),
        description="Demo charge that will diverge (fictional)",
    ),
    ChargeCreate(
        external_id="demo-charge-003",
        payer_reference="cliente-ficticio-003",
        amount_cents=42000,
        due_date=date(2026, 12, 15),
        description="Demo charge still pending (fictional)",
    ),
]

PAYMENTS = [
    (
        PaymentCreate(
            end_to_end_id="E00000000202612060001",
            charge_external_id="demo-charge-001",
            payer_reference="cliente-ficticio-001",
            amount_cents=15000,
            paid_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
        ),
        "demo-seed-payment-001",
    ),
    (
        PaymentCreate(
            end_to_end_id="E00000000202612060002",
            charge_external_id="demo-charge-002",
            payer_reference="cliente-ficticio-002",
            amount_cents=8000,
            paid_at=datetime(2026, 12, 6, 12, 5, tzinfo=UTC),
        ),
        "demo-seed-payment-002",
    ),
    (
        PaymentCreate(
            end_to_end_id="E00000000202612060003",
            charge_external_id=None,
            payer_reference="cliente-ficticio-999",
            amount_cents=12345,
            paid_at=datetime(2026, 12, 6, 12, 10, tzinfo=UTC),
        ),
        "demo-seed-payment-003",
    ),
]


def main() -> None:
    init_db()
    db = SessionLocal()
    try:
        for charge in CHARGES:
            try:
                services.create_charge(db, charge)
                print(f"charge created: {charge.external_id}")
            except ApiError as exc:
                db.rollback()
                print(f"charge skipped ({exc.code}): {charge.external_id}")
        for payment, key in PAYMENTS:
            _, created = services.ingest_payment(db, payment, key)
            print(
                f"payment {'created' if created else 'replayed'}: "
                f"{payment.end_to_end_id}"
            )
        print("report:", services.reconciliation_report(db))
    finally:
        db.close()


if __name__ == "__main__":
    main()

"""PostgreSQL integration suite: constraints, concurrency, transactions.

Skipped unless TEST_DATABASE_URL points at a disposable PostgreSQL
database (CI provides one as a service). SQLite cannot prove row-lock
or real concurrent-transaction behaviour, so those guarantees are
verified here against the real engine.
"""

from __future__ import annotations

import os
import threading
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import services
from app.database import Base
from app.models import Charge, ChargeStatus, Payment, PaymentStatus
from app.schemas import ChargeCreate, PaymentCreate

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        not TEST_DATABASE_URL,
        reason="TEST_DATABASE_URL not set (PostgreSQL integration suite)",
    ),
]


@pytest.fixture()
def pg_factory():
    engine = create_engine(TEST_DATABASE_URL)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def _charge_payload() -> ChargeCreate:
    return ChargeCreate(
        external_id="charge-001",
        payer_reference="payer-001",
        amount_cents=15000,
        due_date="2026-12-10",
    )


def _payment_payload(suffix: str) -> PaymentCreate:
    return PaymentCreate(
        end_to_end_id=f"E0000000020261206000{suffix}",
        charge_external_id="charge-001",
        payer_reference="payer-001",
        amount_cents=15000,
        paid_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
    )


def test_postgres_constraints_reject_negative_amount(pg_factory):
    with pg_factory() as db:
        db.add(
            Charge(
                external_id="charge-neg",
                payer_reference="payer-001",
                amount_cents=-1,
                due_date=datetime(2026, 12, 10).date(),
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()


def test_postgres_concurrent_settlement_settles_once(pg_factory):
    with pg_factory() as db:
        services.create_charge(db, _charge_payload())

    results: list[str] = []
    errors: list[Exception] = []

    def ingest(suffix: str) -> None:
        try:
            with pg_factory() as db:
                payment, _ = services.ingest_payment(
                    db, _payment_payload(suffix), f"key-{suffix}"
                )
                results.append(payment.status.value)
        except Exception as exc:  # noqa: BLE001 - reported via assertion
            errors.append(exc)

    threads = [threading.Thread(target=ingest, args=(s,)) for s in ("1", "2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, errors
    assert sorted(results) == ["duplicate", "matched"]
    with pg_factory() as db:
        charge = db.scalar(select(Charge).where(Charge.external_id == "charge-001"))
        assert charge.status == ChargeStatus.PAID
        matched = db.scalar(
            select(func.count())
            .select_from(Payment)
            .where(Payment.status == PaymentStatus.MATCHED)
        )
        assert matched == 1


def test_postgres_concurrent_same_idempotency_key_replays(pg_factory):
    with pg_factory() as db:
        services.create_charge(db, _charge_payload())

    outcomes: list[tuple[int, bool]] = []
    errors: list[Exception] = []

    def ingest() -> None:
        try:
            with pg_factory() as db:
                payment, created = services.ingest_payment(
                    db, _payment_payload("1"), "key-same"
                )
                outcomes.append((payment.id, created))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=ingest) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, errors
    assert len({payment_id for payment_id, _ in outcomes}) == 1
    assert sorted(created for _, created in outcomes) == [False, True]

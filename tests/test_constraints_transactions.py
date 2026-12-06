from datetime import UTC, date, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import services
from app.database import Base
from app.models import Charge, ChargeStatus, Payment, PaymentStatus
from app.schemas import ChargeCreate, PaymentCreate


@pytest.fixture()
def factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _charge(**overrides) -> Charge:
    data = {
        "external_id": "charge-001",
        "payer_reference": "payer-001",
        "amount_cents": 15000,
        "due_date": date(2026, 12, 10),
    }
    data.update(overrides)
    return Charge(**data)


def _payment(**overrides) -> Payment:
    data = {
        "end_to_end_id": "E00000000202612060001",
        "amount_cents": 15000,
        "paid_at": datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
        "idempotency_key": "key-001",
        "request_fingerprint": "f" * 64,
    }
    data.update(overrides)
    return Payment(**data)


def test_db_rejects_non_positive_charge_amount(factory):
    with factory() as db:
        db.add(_charge(amount_cents=0))
        with pytest.raises(IntegrityError):
            db.commit()


def test_db_rejects_negative_payment_amount(factory):
    with factory() as db:
        db.add(_payment(amount_cents=-100))
        with pytest.raises(IntegrityError):
            db.commit()


def test_db_rejects_payment_with_unknown_charge_fk(factory):
    with factory() as db:
        db.add(_payment(charge_id=999999))
        with pytest.raises(IntegrityError):
            db.commit()


def test_db_rejects_matched_payment_with_nonzero_divergence(factory):
    with factory() as db:
        db.add(_payment(status=PaymentStatus.MATCHED, divergence_cents=500))
        with pytest.raises(IntegrityError):
            db.commit()


def test_mid_transaction_failure_rolls_back_whole_run(factory, monkeypatch):
    with factory() as db:
        services.create_charge(
            db,
            ChargeCreate(
                external_id="charge-a",
                payer_reference="payer-a",
                amount_cents=5000,
                due_date="2026-12-10",
            ),
        )
        services.create_charge(
            db,
            ChargeCreate(
                external_id="charge-b",
                payer_reference="payer-b",
                amount_cents=6000,
                due_date="2026-12-10",
            ),
        )
        for suffix, payer, amount in (("1", "payer-a", 5000), ("2", "payer-b", 6000)):
            services.ingest_payment(
                db,
                PaymentCreate(
                    end_to_end_id=f"E0000000020261206000{suffix}",
                    payer_reference=payer,
                    amount_cents=amount,
                    paid_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
                ),
                f"key-{suffix}",
            )

    original = services._apply_match
    calls = {"n": 0}

    def flaky(db, payment, charge, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated failure mid-run")
        return original(db, payment, charge, **kwargs)

    monkeypatch.setattr(services, "_apply_match", flaky)
    with factory() as db:
        with pytest.raises(RuntimeError):
            services.run_reconciliation(db)
    monkeypatch.undo()
    with factory() as db:
        charges = list(db.scalars(select(Charge).order_by(Charge.id)))
        payments = list(db.scalars(select(Payment).order_by(Payment.id)))
        # Nothing from the failed run persisted: no partial settlement.
        assert all(c.status == ChargeStatus.PENDING for c in charges)
        assert all(p.status == PaymentStatus.UNMATCHED for p in payments)
        # And a clean retry settles both.
        result = services.run_reconciliation(db)
        assert result["newly_matched"] == 2

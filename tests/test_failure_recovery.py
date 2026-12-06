"""Failure-recovery: no inconsistent states after simulated crashes."""

from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import services
from app.database import Base, get_db
from app.main import app
from app.models import AuditEvent, Charge, ChargeStatus, Payment, PaymentStatus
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


def _seed(factory):
    with factory() as db:
        services.create_charge(
            db,
            ChargeCreate(
                external_id="charge-001",
                payer_reference="payer-001",
                amount_cents=15000,
                due_date=date(2026, 12, 10),
            ),
        )


def _payload(ref="charge-001"):
    return PaymentCreate(
        end_to_end_id="E00000000202612060001",
        charge_external_id=ref,
        payer_reference="payer-001",
        amount_cents=15000,
        paid_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
    )


def test_failure_during_ingestion_rolls_back_then_retry_succeeds(factory, monkeypatch):
    _seed(factory)
    with factory() as db:
        real_commit = db.commit
        calls = {"n": 0}

        def flaky_commit():
            calls["n"] += 1
            if calls["n"] == 1:
                raise OperationalError("commit", {}, Exception("connection lost"))
            return real_commit()

        monkeypatch.setattr(db, "commit", flaky_commit)
        with pytest.raises(OperationalError):
            services.ingest_payment(db, _payload(), "key-001")
        db.rollback()
        # Nothing persisted: no payment, charge untouched, no audit rows
        # from the failed attempt.
        assert db.scalar(select(func.count(Payment.id))) == 0
        assert db.scalar(select(Charge)).status == ChargeStatus.PENDING
        assert (
            db.scalar(
                select(func.count(AuditEvent.id)).where(
                    AuditEvent.event_type == "payment_received"
                )
            )
            == 0
        )
        # Repeated request after the failure succeeds exactly once.
        monkeypatch.setattr(db, "commit", real_commit)
        payment, created = services.ingest_payment(db, _payload(), "key-001")
        assert created and payment.status == PaymentStatus.MATCHED
        replay, created = services.ingest_payment(db, _payload(), "key-001")
        assert not created and replay.id == payment.id
        assert db.scalar(select(func.count(Payment.id))) == 1


def test_failure_during_reconciliation_rolls_back_whole_run(factory, monkeypatch):
    _seed(factory)
    with factory() as db:
        services.ingest_payment(db, _payload(ref="late-charge"), "key-001")
        services.create_charge(
            db,
            ChargeCreate(
                external_id="late-charge",
                payer_reference="payer-001",
                amount_cents=15000,
                due_date=date(2026, 12, 10),
            ),
        )
    original = services._apply_match

    def boom(db, payment, charge, **kwargs):
        raise RuntimeError("simulated crash mid-reconciliation")

    monkeypatch.setattr(services, "_apply_match", boom)
    with factory() as db:
        with pytest.raises(RuntimeError):
            services.run_reconciliation(db)
    monkeypatch.setattr(services, "_apply_match", original)
    with factory() as db:
        payment = db.scalar(select(Payment))
        charge = db.scalar(select(Charge).where(Charge.external_id == "late-charge"))
        assert payment.status == PaymentStatus.UNMATCHED
        assert charge.status == ChargeStatus.PENDING
        result = services.run_reconciliation(db)
        assert result["newly_matched"] == 1


def test_database_connection_loss_leaves_state_unchanged(factory, monkeypatch):
    _seed(factory)
    with factory() as db:
        services.ingest_payment(db, _payload(ref="late-charge"), "key-001")

    def dead_scalars(*args, **kwargs):
        raise OperationalError("select", {}, Exception("connection lost"))

    with factory() as db:
        monkeypatch.setattr(db, "scalars", dead_scalars)
        with pytest.raises(OperationalError):
            services.run_reconciliation(db)
        db.rollback()
    with factory() as db:
        assert db.scalar(select(Payment)).status == PaymentStatus.UNMATCHED
        assert db.scalar(select(Charge)).status == ChargeStatus.PENDING


def test_restart_with_pending_operations(tmp_path):
    """New app instance against the same DB file settles pending work."""
    url = f"sqlite:///{tmp_path}/restart.db"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    try:
        with TestClient(app) as client:
            response = client.post(
                "/payments",
                json={
                    "end_to_end_id": "E00000000202612060001",
                    "charge_external_id": "late-charge",
                    "payer_reference": "payer-001",
                    "amount_cents": 15000,
                    "paid_at": "2026-12-06T12:00:00Z",
                },
                headers={"Idempotency-Key": "key-001"},
            )
            assert response.json()["status"] == "unmatched"
        # "Restart": brand-new client/engine against the same file.
        engine2 = create_engine(url, connect_args={"check_same_thread": False})
        factory2 = sessionmaker(bind=engine2, autoflush=False, expire_on_commit=False)

        def override2():
            db = factory2()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override2
        with TestClient(app) as client:
            assert client.get("/ready").status_code == 200
            client.post(
                "/charges",
                json={
                    "external_id": "late-charge",
                    "payer_reference": "payer-001",
                    "amount_cents": 15000,
                    "due_date": "2026-12-10",
                },
            )
            result = client.post("/reconciliation/run").json()
            assert result["newly_matched"] == 1
            assert client.get("/charges/late-charge").json()["status"] == "paid"
    finally:
        app.dependency_overrides.clear()

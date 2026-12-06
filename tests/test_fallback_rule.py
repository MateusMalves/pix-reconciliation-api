"""P0 regression tests: fallback must never redirect a payment whose
referenced charge exists but is settled/cancelled."""

from datetime import date

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import services
from app.database import Base
from app.models import Charge, ChargeStatus, Payment
from app.schemas import PaymentCreate
from tests.conftest import make_charge, make_payment


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    yield session
    session.close()


def _charge(db, external_id, status=ChargeStatus.PENDING, amount=5000, payer="payer-x"):
    charge = Charge(
        external_id=external_id,
        payer_reference=payer,
        amount_cents=amount,
        due_date=date(2026, 12, 10),
        status=status,
    )
    db.add(charge)
    db.commit()
    return charge


def _payload(ref, amount=5000, payer="payer-x", e2e="E00000000202612060001"):
    return PaymentCreate(
        end_to_end_id=e2e,
        charge_external_id=ref,
        payer_reference=payer,
        amount_cents=amount,
        paid_at="2026-12-06T12:00:00Z",
    )


def test_nonexistent_reference_fallback_valid(client):
    make_charge(client, external_id="charge-a", amount_cents=5000, payer="payer-x")
    make_payment(
        client, charge_external_id="does-not-exist", amount_cents=5000, payer="payer-x"
    )
    result = client.post("/reconciliation/run").json()
    assert result["newly_matched"] == 1
    assert client.get("/charges/charge-a").json()["status"] == "paid"


def test_settled_reference_not_redirected_at_ingestion(client):
    # Referenced charge settled; another open charge shares payer+amount.
    make_charge(client, external_id="charge-a", amount_cents=5000, payer="payer-x")
    make_charge(client, external_id="charge-b", amount_cents=5000, payer="payer-x")
    make_payment(
        client, charge_external_id="charge-a", amount_cents=5000, payer="payer-x"
    )
    response = make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        charge_external_id="charge-a",
        amount_cents=5000,
        payer="payer-x",
        key="key-002",
    )
    body = response.json()
    assert body["status"] == "duplicate"
    assert body["status_reason"] == "already_settled"
    assert client.get("/charges/charge-b").json()["status"] == "pending"


def test_settled_reference_not_redirected_in_run(db):
    # Payment ingested before referenced charge existed; by run time the
    # referenced charge exists and is paid, another candidate is open.
    payment, _ = services.ingest_payment(db, _payload("charge-a"), "key-1")
    assert payment.status.value == "unmatched"
    _charge(db, "charge-a", status=ChargeStatus.PAID)
    other = _charge(db, "charge-b")
    result = services.run_reconciliation(db)
    db.refresh(payment)
    db.refresh(other)
    assert payment.status.value == "duplicate"
    assert payment.charge_id != other.id
    assert other.status == ChargeStatus.PENDING
    assert result["newly_duplicate"] == 1
    assert result["newly_matched"] == 0


def test_cancelled_reference_not_redirected_at_ingestion(db):
    cancelled = _charge(db, "charge-a", status=ChargeStatus.CANCELLED)
    other = _charge(db, "charge-b")
    payment, _ = services.ingest_payment(db, _payload("charge-a"), "key-1")
    db.refresh(other)
    assert payment.status.value == "divergent"
    assert payment.status_reason == "charge_cancelled"
    assert payment.charge_id == cancelled.id
    assert other.status == ChargeStatus.PENDING
    # And a reconciliation run cannot redirect it either.
    result = services.run_reconciliation(db)
    assert result["newly_matched"] == 0
    db.refresh(other)
    assert other.status == ChargeStatus.PENDING


def test_cancelled_reference_not_redirected_in_run(db):
    payment, _ = services.ingest_payment(db, _payload("charge-a"), "key-1")
    _charge(db, "charge-a", status=ChargeStatus.CANCELLED)
    other = _charge(db, "charge-b")
    result = services.run_reconciliation(db)
    db.refresh(payment)
    db.refresh(other)
    assert payment.status.value == "divergent"
    assert payment.status_reason == "charge_cancelled"
    assert other.status == ChargeStatus.PENDING
    assert result["newly_divergent"] == 1
    assert result["newly_matched"] == 0


def test_fallback_multiple_candidates_marked_ambiguous(client):
    make_charge(client, external_id="charge-a", amount_cents=5000, payer="payer-x")
    make_charge(client, external_id="charge-b", amount_cents=5000, payer="payer-x")
    make_payment(
        client, charge_external_id="does-not-exist", amount_cents=5000, payer="payer-x"
    )
    result = client.post("/reconciliation/run").json()
    assert result["newly_matched"] == 0
    assert result["newly_ambiguous"] == 1
    payments = client.get("/payments").json()["items"]
    assert payments[0]["status"] == "unmatched"
    assert payments[0]["status_reason"] == "ambiguous_match"
    assert payments[0]["charge_id"] is None


def test_fallback_no_candidate_stays_unmatched(client):
    make_payment(
        client, charge_external_id="does-not-exist", amount_cents=5000, payer="payer-x"
    )
    result = client.post("/reconciliation/run").json()
    assert result["still_unmatched"] == 1
    assert result["newly_ambiguous"] == 0


def test_payment_cannot_be_redirected_after_reference_appears(db):
    # Two open candidates would make fallback ambiguous, but the payment
    # references one of them explicitly: it must bind to that one only.
    payment, _ = services.ingest_payment(db, _payload("charge-b"), "key-1")
    _charge(db, "charge-a")
    target = _charge(db, "charge-b")
    services.run_reconciliation(db)
    db.refresh(payment)
    assert payment.status.value == "matched"
    assert payment.charge_id == target.id
    charges = db.scalars(select(Charge).order_by(Charge.id)).all()
    assert charges[0].status == ChargeStatus.PENDING
    assert charges[1].status == ChargeStatus.PAID
    assert db.scalar(select(Payment)).charge_id == target.id

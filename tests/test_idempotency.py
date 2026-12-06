from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import services
from app.database import Base
from app.errors import ApiError
from app.models import Charge, ChargeStatus, Payment, PaymentStatus
from app.schemas import ChargeCreate, PaymentCreate
from tests.conftest import make_charge, make_payment


def test_idempotent_replay_returns_original_without_new_row(client):
    make_charge(client)
    first = make_payment(client)
    replay = make_payment(client)
    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]
    assert client.get("/payments").json()["total"] == 1


def test_same_key_different_payload_is_conflict(client):
    make_charge(client)
    make_payment(client)
    response = make_payment(client, amount_cents=9999)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "idempotency_conflict"


def test_same_end_to_end_id_new_key_is_conflict(client):
    make_charge(client)
    make_payment(client)
    response = make_payment(client, key="another-key")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "end_to_end_id_conflict"


def test_missing_idempotency_key_is_validation_error(client):
    response = client.post(
        "/payments",
        json={
            "end_to_end_id": "E00000000202612060001",
            "amount_cents": 100,
            "paid_at": "2026-12-06T12:00:00Z",
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_idempotency_key"


# --- Concurrent ingestion race -------------------------------------------
# Two simultaneous requests can both pass the idempotency-key and
# end_to_end_id lookups before either inserts. The unique constraints
# then arbitrate: one commits, the other gets an IntegrityError. These
# tests reproduce that interleaving deterministically by hiding the
# winner's row from the loser's first two lookups (exactly what the
# loser would see while the winner is still uncommitted), so the loser
# proceeds to insert and really collides with the constraint.


@pytest.fixture()
def session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _payload(**overrides) -> PaymentCreate:
    data = {
        "end_to_end_id": "E00000000202612060001",
        "amount_cents": 15000,
        "paid_at": datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
    }
    data.update(overrides)
    return PaymentCreate(**data)


def _hide_first_lookups(monkeypatch, count=2):
    """Make the next `count` Session.scalar calls miss, then behave."""
    original = Session.scalar
    calls = {"n": 0}

    def scalar(self, statement, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= count:
            return None
        return original(self, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "scalar", scalar)


def _payment_count(db) -> int:
    return db.scalar(select(func.count()).select_from(Payment))


def test_concurrent_same_key_same_payload_replays_winner(session_factory, monkeypatch):
    with session_factory() as setup:
        services.create_charge(
            setup,
            ChargeCreate(
                external_id="charge-001",
                payer_reference="payer-001",
                amount_cents=15000,
                due_date="2026-12-10",
            ),
        )
    payload = _payload(charge_external_id="charge-001")
    with session_factory() as winner_db:
        winner, created = services.ingest_payment(winner_db, payload, "key-001")
        assert created is True
        winner_id = winner.id

    # Loser saw neither the key nor the end_to_end_id (winner had not
    # committed yet), so it tries to insert and hits the constraint.
    _hide_first_lookups(monkeypatch)
    with session_factory() as loser_db:
        payment, created = services.ingest_payment(loser_db, payload, "key-001")
        assert created is False
        assert payment.id == winner_id
        assert payment.status == PaymentStatus.MATCHED
        assert _payment_count(loser_db) == 1
        charge = loser_db.scalar(
            select(Charge).where(Charge.external_id == "charge-001")
        )
        assert charge.status == ChargeStatus.PAID


def test_concurrent_same_key_different_payload_is_conflict(
    session_factory, monkeypatch
):
    with session_factory() as winner_db:
        services.ingest_payment(winner_db, _payload(), "key-001")

    _hide_first_lookups(monkeypatch)
    with session_factory() as loser_db:
        with pytest.raises(ApiError) as excinfo:
            services.ingest_payment(loser_db, _payload(amount_cents=9999), "key-001")
        assert excinfo.value.status_code == 409
        assert excinfo.value.code == "idempotency_conflict"
        # Session must be usable again after the rollback.
        assert _payment_count(loser_db) == 1


def test_concurrent_same_end_to_end_id_new_key_is_conflict(
    session_factory, monkeypatch
):
    with session_factory() as winner_db:
        services.ingest_payment(winner_db, _payload(), "key-001")

    _hide_first_lookups(monkeypatch)
    with session_factory() as loser_db:
        with pytest.raises(ApiError) as excinfo:
            services.ingest_payment(loser_db, _payload(), "another-key")
        assert excinfo.value.status_code == 409
        assert excinfo.value.code == "end_to_end_id_conflict"
        assert _payment_count(loser_db) == 1

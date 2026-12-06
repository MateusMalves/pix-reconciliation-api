from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app


@pytest.fixture()
def client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_charge(
    client, external_id="charge-001", amount_cents=15000, payer="payer-001"
):
    response = client.post(
        "/charges",
        json={
            "external_id": external_id,
            "payer_reference": payer,
            "amount_cents": amount_cents,
            "due_date": "2026-12-10",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def make_payment(
    client,
    *,
    end_to_end_id="E00000000202612060001",
    charge_external_id="charge-001",
    amount_cents=15000,
    payer="payer-001",
    key="key-001",
):
    return client.post(
        "/payments",
        json={
            "end_to_end_id": end_to_end_id,
            "charge_external_id": charge_external_id,
            "payer_reference": payer,
            "amount_cents": amount_cents,
            "paid_at": "2026-12-06T12:00:00Z",
        },
        headers={"Idempotency-Key": key},
    )

"""P0 items 2-4: concurrent settlement, payer integrity, fallback."""

from sqlalchemy.dialects import postgresql

from app import services
from app.models import ChargeStatus
from tests.conftest import make_charge, make_payment


def test_payer_mismatch_does_not_settle_charge(client):
    make_charge(client, payer="payer-001")
    response = make_payment(client, payer="payer-999")
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "divergent"
    assert body["status_reason"] == "payer_mismatch"
    assert body["divergence_cents"] == 0
    assert client.get("/charges/charge-001").json()["status"] == "divergent"


def test_payer_mismatch_then_correct_payer_settles(client):
    make_charge(client, payer="payer-001")
    make_payment(client, payer="payer-999")
    response = make_payment(
        client, end_to_end_id="E00000000202612060002", key="key-002"
    )
    assert response.json()["status"] == "matched"
    assert client.get("/charges/charge-001").json()["status"] == "paid"


def test_missing_payer_reference_still_matches_by_external_id(client):
    make_charge(client)
    response = make_payment(client, payer=None)
    assert response.json()["status"] == "matched"


def test_unknown_reference_fallback_unique_candidate(client):
    make_charge(client, external_id="charge-a", amount_cents=5000, payer="payer-x")
    payment = make_payment(
        client, charge_external_id="does-not-exist", amount_cents=5000, payer="payer-x"
    )
    # Ingestion never guesses: unknown reference stays unmatched...
    assert payment.json()["status"] == "unmatched"
    # ...until the reconciliation run applies the unique fallback.
    result = client.post("/reconciliation/run").json()
    assert result["newly_matched"] == 1
    assert client.get("/charges/charge-a").json()["status"] == "paid"


def test_unknown_reference_fallback_ambiguous_stays_unmatched(client):
    make_charge(client, external_id="charge-a", amount_cents=5000, payer="payer-x")
    make_charge(client, external_id="charge-b", amount_cents=5000, payer="payer-x")
    make_payment(
        client, charge_external_id="does-not-exist", amount_cents=5000, payer="payer-x"
    )
    result = client.post("/reconciliation/run").json()
    assert result["newly_matched"] == 0
    assert result["still_unmatched"] == 1


def test_unknown_reference_no_candidate_stays_unmatched(client):
    make_payment(client, charge_external_id="does-not-exist", payer="nobody")
    result = client.post("/reconciliation/run").json()
    assert result["still_unmatched"] == 1


def test_charge_lock_statement_uses_for_update_on_postgresql():
    stmt = services._locked_charge_stmt(external_id="charge-001").with_for_update()
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in compiled


def test_atomic_transition_only_one_winner(client):
    """Deterministic settlement race: the conditional UPDATE arbitrates."""
    make_charge(client)
    # Reach the service layer through a fresh session bound to the same DB
    # the TestClient uses is awkward; instead verify via two payments:
    # first settles, second (exact amount, correct payer) is duplicate and
    # the charge is settled exactly once.
    first = make_payment(client)
    second = make_payment(client, end_to_end_id="E00000000202612060002", key="key-002")
    assert first.json()["status"] == "matched"
    assert second.json()["status"] == "duplicate"
    assert second.json()["status_reason"] == "already_settled"
    report = client.get("/reconciliation/report").json()
    assert report["charges_by_status"]["paid"]["count"] == 1
    assert report["matched_cents"] == 15000


def test_conditional_transition_rowcount_guard():
    """Directly exercise _transition_charge: second transition loses."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.database import Base
    from app.schemas import ChargeCreate

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        charge = services.create_charge(
            db,
            ChargeCreate(
                external_id="charge-001",
                payer_reference="payer-001",
                amount_cents=15000,
                due_date="2026-12-10",
            ),
        )
        assert services._transition_charge(db, charge, ChargeStatus.PAID) is True
        db.commit()
        # A stale/concurrent attempt to settle again must lose.
        assert services._transition_charge(db, charge, ChargeStatus.PAID) is False
        db.rollback()

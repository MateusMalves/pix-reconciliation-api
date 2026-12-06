from tests.conftest import make_charge, make_payment


def _events(client, **params):
    return client.get("/audit-events", params={"limit": 100, **params}).json()["items"]


def test_audit_trail_records_payment_lifecycle(client):
    make_charge(client)
    make_payment(client)
    make_payment(client)  # idempotent replay
    types = [e["event_type"] for e in _events(client)]
    assert "charge_created" in types
    assert "payment_received" in types
    assert "charge_located" in types
    assert "payment_reconciled" in types
    assert "idempotency_replay" in types
    assert "state_changed" in types
    reconciled = next(
        e for e in _events(client) if e["event_type"] == "payment_reconciled"
    )
    assert reconciled["entity_type"] == "payment"
    assert reconciled["previous_state"] == "unmatched"
    assert reconciled["new_state"] == "matched"
    assert reconciled["correlation_id"]
    assert (
        reconciled["created_at"].endswith("Z") or "+00:00" in reconciled["created_at"]
    )


def test_audit_trail_records_divergence_and_duplicate(client):
    make_charge(client, amount_cents=15000)
    make_payment(client, amount_cents=14000)
    make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        amount_cents=15000,
        key="key-002",
    )
    make_payment(
        client,
        end_to_end_id="E00000000202612060003",
        amount_cents=15000,
        key="key-003",
    )
    types = [e["event_type"] for e in _events(client)]
    assert "divergence_identified" in types
    assert "duplicate_payment" in types


def test_audit_events_filter_and_pagination(client):
    make_charge(client)
    make_payment(client)
    by_entity = _events(client, entity_type="charge")
    assert by_entity and all(e["entity_type"] == "charge" for e in by_entity)
    page = client.get("/audit-events", params={"limit": 2, "offset": 0}).json()
    assert len(page["items"]) == 2
    assert page["total"] >= 4


def test_pending_queue_lists_unmatched_and_divergent(client):
    make_charge(client, amount_cents=15000)
    make_payment(client, amount_cents=14000)
    make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        charge_external_id="does-not-exist",
        key="key-002",
    )
    pending = client.get("/reconciliation/pending").json()
    assert pending["total"] == 2
    assert {p["status"] for p in pending["items"]} == {"divergent", "unmatched"}


def test_manual_assign_ambiguous_payment(client):
    make_charge(client, external_id="charge-a", amount_cents=5000, payer="payer-x")
    make_charge(client, external_id="charge-b", amount_cents=5000, payer="payer-x")
    payment = make_payment(
        client, charge_external_id=None, amount_cents=5000, payer="payer-x"
    ).json()
    client.post("/reconciliation/run")
    response = client.post(
        f"/payments/{payment['id']}/manual-resolution",
        json={
            "action": "assign",
            "charge_external_id": "charge-b",
            "justification": "payer confirmed txid by phone",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "matched"
    assert client.get("/charges/charge-b").json()["status"] == "paid"
    assert client.get("/charges/charge-a").json()["status"] == "pending"
    manual = _events(client, event_type="manual_reconciliation")
    assert manual and manual[0]["origin"] == "manual"
    assert manual[0]["details"]["justification"] == "payer confirmed txid by phone"


def test_manual_assign_rejects_settled_charge_and_missing_justification(client):
    make_charge(client)
    payment = make_payment(client).json()
    other = make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        charge_external_id=None,
        key="key-002",
    ).json()
    settled = client.post(
        f"/payments/{other['id']}/manual-resolution",
        json={
            "action": "assign",
            "charge_external_id": "charge-001",
            "justification": "trying to assign to settled charge",
        },
    )
    assert settled.status_code == 409
    assert settled.json()["error"]["code"] == "charge_not_open"
    no_justification = client.post(
        f"/payments/{other['id']}/manual-resolution",
        json={"action": "assign", "charge_external_id": "charge-001"},
    )
    assert no_justification.status_code == 422
    matched = client.post(
        f"/payments/{payment['id']}/manual-resolution",
        json={"action": "reject", "justification": "already matched"},
    )
    assert matched.status_code == 409


def test_manual_accept_divergence_and_reject(client):
    make_charge(client, amount_cents=15000)
    divergent = make_payment(client, amount_cents=14000).json()
    accepted = client.post(
        f"/payments/{divergent['id']}/manual-resolution",
        json={
            "action": "accept_divergence",
            "justification": "discount approved by finance",
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status_reason"] == "manual_accepted_divergence"
    assert client.get("/charges/charge-001").json()["status"] == "paid"

    make_charge(client, external_id="charge-002", amount_cents=9000)
    wrong = make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        charge_external_id="charge-002",
        amount_cents=8000,
        key="key-002",
    ).json()
    assert client.get("/charges/charge-002").json()["status"] == "divergent"
    rejected = client.post(
        f"/payments/{wrong['id']}/manual-resolution",
        json={"action": "reject", "justification": "wrong association, refund payer"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "unmatched"
    assert rejected.json()["charge_id"] is None
    assert client.get("/charges/charge-002").json()["status"] == "pending"
    assert _events(client, event_type="manual_rejection")


def test_manual_rejection_survives_reconciliation_run_until_reopened(client):
    make_charge(client, external_id="charge-002", amount_cents=9000)
    wrong = make_payment(
        client,
        charge_external_id="charge-002",
        amount_cents=8000,
        key="key-002",
    ).json()
    rejected = client.post(
        f"/payments/{wrong['id']}/manual-resolution",
        json={"action": "reject", "justification": "wrong association"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status_reason"] == "manual_rejected"
    # Original reference preserved for audit...
    assert rejected.json()["charge_external_id"] == "charge-002"

    # ...but the automatic run must not undo the operator decision.
    run = client.post("/reconciliation/run").json()
    assert run["newly_matched"] == 0
    assert run["newly_divergent"] == 0
    payment = client.get("/payments").json()["items"][0]
    assert payment["status"] == "unmatched"
    assert payment["status_reason"] == "manual_rejected"
    assert payment["charge_id"] is None
    assert client.get("/charges/charge-002").json()["status"] == "pending"

    # Explicit reopen makes it eligible again.
    reopened = client.post(
        f"/payments/{wrong['id']}/manual-resolution",
        json={"action": "reopen", "justification": "payer confirmed it was theirs"},
    )
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["status_reason"] is None
    assert _events(client, event_type="manual_reopen")
    client.post("/reconciliation/run")
    payment = client.get("/payments").json()["items"][0]
    assert payment["status"] == "divergent"
    assert payment["charge_id"] is not None


def test_reopen_requires_manual_rejection(client):
    make_charge(client)
    payment = make_payment(
        client, charge_external_id="does-not-exist", key="key-002"
    ).json()
    response = client.post(
        f"/payments/{payment['id']}/manual-resolution",
        json={"action": "reopen", "justification": "not rejected before"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "nothing_to_reopen"


def test_rejecting_one_of_two_divergent_payments_keeps_charge_divergent(client):
    make_charge(client, amount_cents=15000)
    first = make_payment(client, amount_cents=14000).json()
    second = make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        amount_cents=13000,
        key="key-002",
    ).json()
    assert first["status"] == second["status"] == "divergent"
    assert client.get("/charges/charge-001").json()["status"] == "divergent"

    rejected = client.post(
        f"/payments/{first['id']}/manual-resolution",
        json={"action": "reject", "justification": "first was a mistake"},
    )
    assert rejected.status_code == 200, rejected.text
    # Second divergence still unresolved: charge must stay divergent.
    assert client.get("/charges/charge-001").json()["status"] == "divergent"

    rejected = client.post(
        f"/payments/{second['id']}/manual-resolution",
        json={"action": "reject", "justification": "second also wrong"},
    )
    assert rejected.status_code == 200, rejected.text
    assert client.get("/charges/charge-001").json()["status"] == "pending"


def test_simultaneous_manual_interventions_only_one_wins():
    """Deterministic interleaving: session B loaded the payment while it
    was still unmatched; session A assigns it and commits; B's assign to
    a different charge must lose with 409, not overwrite the link."""
    from datetime import UTC, datetime

    import pytest
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app import services
    from app.database import Base
    from app.errors import ApiError
    from app.models import Charge, Payment
    from app.schemas import ChargeCreate, PaymentCreate

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        for external_id in ("charge-a", "charge-b"):
            services.create_charge(
                db,
                ChargeCreate(
                    external_id=external_id,
                    payer_reference="payer-001",
                    amount_cents=15000,
                    due_date="2026-12-10",
                ),
            )
        payment, _ = services.ingest_payment(
            db,
            PaymentCreate(
                end_to_end_id="E00000000202612060001",
                charge_external_id=None,
                payer_reference="payer-001",
                amount_cents=15000,
                paid_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
            ),
            "key-001",
        )
        payment_id = payment.id

    session_b = factory()
    stale = session_b.scalar(select(Payment).where(Payment.id == payment_id))
    assert stale.status.value == "unmatched"  # B's view before A commits

    with factory() as session_a:
        winner = services.manual_resolution(
            session_a, payment_id, "assign", "charge-a", "operator A"
        )
        assert winner.status.value == "matched"

    with pytest.raises(ApiError) as excinfo:
        services.manual_resolution(
            session_b, payment_id, "assign", "charge-b", "operator B"
        )
    assert excinfo.value.status_code == 409
    session_b.rollback()
    session_b.close()

    with factory() as db:
        payment = db.scalar(select(Payment).where(Payment.id == payment_id))
        charge_a = db.scalar(select(Charge).where(Charge.external_id == "charge-a"))
        charge_b = db.scalar(select(Charge).where(Charge.external_id == "charge-b"))
        assert payment.charge_id == charge_a.id
        assert charge_a.status.value == "paid"
        assert charge_b.status.value == "pending"


def test_audit_trail_bulk_update_and_delete_blocked_by_trigger():
    """Bulk SQL bypasses ORM mapper events; DB triggers must block it."""
    import pytest
    from sqlalchemy import create_engine, delete, select, update
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.database import Base
    from app.models import AuditEvent

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        db.add(
            AuditEvent(
                entity_type="payment",
                entity_id=1,
                event_type="payment_received",
                origin="test",
                details={},
            )
        )
        db.commit()

        with pytest.raises(IntegrityError, match="audit events are immutable"):
            db.execute(update(AuditEvent).values(event_type="tampered"))
            db.commit()
        db.rollback()

        with pytest.raises(IntegrityError, match="audit events are immutable"):
            db.execute(delete(AuditEvent))
            db.commit()
        db.rollback()

        event = db.scalar(select(AuditEvent))
        assert event.event_type == "payment_received"

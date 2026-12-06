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

from tests.conftest import make_charge, make_payment


def test_exact_match_pays_charge(client):
    make_charge(client)
    response = make_payment(client)
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "matched"
    assert body["divergence_cents"] == 0
    charge = client.get("/charges/charge-001").json()
    assert charge["status"] == "paid"


def test_amount_divergence_marks_payment_and_charge(client):
    make_charge(client, amount_cents=15000)
    response = make_payment(client, amount_cents=14000)
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "divergent"
    assert body["divergence_cents"] == -1000
    assert client.get("/charges/charge-001").json()["status"] == "divergent"


def test_exact_payment_after_divergence_settles_charge(client):
    make_charge(client, amount_cents=15000)
    make_payment(client, amount_cents=14000)
    response = make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        amount_cents=15000,
        key="key-002",
    )
    assert response.json()["status"] == "matched"
    assert client.get("/charges/charge-001").json()["status"] == "paid"


def test_payment_for_paid_charge_is_duplicate(client):
    make_charge(client)
    make_payment(client)
    response = make_payment(
        client, end_to_end_id="E00000000202612060002", key="key-002"
    )
    assert response.status_code == 201
    assert response.json()["status"] == "duplicate"
    assert client.get("/charges/charge-001").json()["status"] == "paid"


def test_unknown_charge_reference_is_unmatched(client):
    response = make_payment(client, charge_external_id="does-not-exist")
    assert response.status_code == 201
    assert response.json()["status"] == "unmatched"
    assert response.json()["charge_id"] is None


def test_payment_without_reference_is_unmatched(client):
    response = make_payment(client, charge_external_id=None)
    assert response.json()["status"] == "unmatched"


def test_reconciliation_run_matches_payment_created_before_charge(client):
    make_payment(client, charge_external_id="late-charge")
    make_charge(client, external_id="late-charge")
    result = client.post("/reconciliation/run").json()
    assert result == {
        "examined_unmatched": 1,
        "newly_matched": 1,
        "newly_divergent": 0,
        "newly_duplicate": 0,
        "newly_ambiguous": 0,
        "still_unmatched": 0,
    }
    assert client.get("/charges/late-charge").json()["status"] == "paid"


def test_reconciliation_run_unambiguous_payer_amount_match(client):
    make_charge(client, external_id="charge-a", amount_cents=5000, payer="payer-x")
    make_payment(client, charge_external_id=None, amount_cents=5000, payer="payer-x")
    result = client.post("/reconciliation/run").json()
    assert result["newly_matched"] == 1


def test_reconciliation_run_leaves_ambiguous_match_unmatched(client):
    make_charge(client, external_id="charge-a", amount_cents=5000, payer="payer-x")
    make_charge(client, external_id="charge-b", amount_cents=5000, payer="payer-x")
    make_payment(client, charge_external_id=None, amount_cents=5000, payer="payer-x")
    result = client.post("/reconciliation/run").json()
    assert result["newly_matched"] == 0
    assert result["still_unmatched"] == 1

from tests.conftest import make_charge, make_payment


def test_correlation_id_generated_and_echoed(client):
    response = client.get("/health")
    assert response.headers.get("X-Correlation-ID")


def test_correlation_id_propagated(client):
    response = client.get("/health", headers={"X-Correlation-ID": "trace-abc-123"})
    assert response.headers["X-Correlation-ID"] == "trace-abc-123"


def test_unsafe_correlation_id_replaced(client):
    response = client.get(
        "/health", headers={"X-Correlation-ID": "bad id with spaces!"}
    )
    assert response.headers["X-Correlation-ID"] != "bad id with spaces!"


def test_metrics_counts_by_status(client):
    make_charge(client, external_id="c-paid", amount_cents=15000)
    make_charge(client, external_id="c-div", amount_cents=10000, payer="p2")
    make_payment(client, charge_external_id="c-paid")
    make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        charge_external_id="c-div",
        amount_cents=9000,
        payer="p2",
        key="key-002",
    )
    make_payment(
        client,
        end_to_end_id="E00000000202612060003",
        charge_external_id=None,
        amount_cents=100,
        payer="unknown",
        key="key-003",
    )
    make_payment(
        client,
        end_to_end_id="E00000000202612060004",
        charge_external_id="c-paid",
        key="key-004",
    )
    metrics = client.get("/metrics").json()
    assert metrics["payments"] == {
        "matched": 1,
        "divergent": 1,
        "unmatched": 1,
        "duplicate": 1,
    }
    assert metrics["charges"]["paid"] == 1
    assert metrics["charges"]["divergent"] == 1


def test_pagination_max_page_size_enforced(client):
    assert client.get("/payments", params={"limit": 100}).status_code == 200
    assert client.get("/payments", params={"limit": 101}).status_code == 422
    assert client.get("/charges", params={"limit": 101}).status_code == 422
    assert client.get("/charges", params={"offset": -1}).status_code == 422


def test_pagination_deterministic_order_and_filters(client):
    for i in range(6):
        make_charge(
            client,
            external_id=f"charge-{i:03d}",
            payer="payer-even" if i % 2 == 0 else "payer-odd",
        )
    page1 = client.get(
        "/charges", params={"payer_reference": "payer-even", "limit": 2, "offset": 0}
    ).json()
    page2 = client.get(
        "/charges", params={"payer_reference": "payer-even", "limit": 2, "offset": 2}
    ).json()
    assert [c["external_id"] for c in page1["items"]] == ["charge-000", "charge-002"]
    assert [c["external_id"] for c in page2["items"]] == ["charge-004"]
    assert page1["total"] == 3
    beyond = client.get("/charges", params={"limit": 10, "offset": 100}).json()
    assert beyond["items"] == [] and beyond["total"] == 6


def test_payments_filter_combination(client):
    make_charge(client)
    make_payment(client)
    make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        charge_external_id=None,
        payer="someone-else",
        key="key-002",
    )
    matched = client.get(
        "/payments", params={"status": "matched", "payer_reference": "payer-001"}
    ).json()
    assert matched["total"] == 1
    none = client.get(
        "/payments", params={"status": "matched", "payer_reference": "someone-else"}
    ).json()
    assert none["total"] == 0


# --- Negative scenarios (item 14 gaps) ------------------------------------


def test_invalid_json_body_is_structured_422(client):
    response = client.post(
        "/charges",
        content="{not json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_missing_required_fields_is_structured_422(client):
    response = client.post("/charges", json={"external_id": "charge-001"})
    assert response.status_code == 422
    fields = {d["field"] for d in response.json()["error"]["details"]}
    assert "body.amount_cents" in fields


def test_oversized_idempotency_key_rejected(client):
    response = make_payment(client, key="k" * 129)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_idempotency_key"

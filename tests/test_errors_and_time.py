from tests.conftest import make_charge, make_payment


def test_unknown_route_404_uses_error_format(client):
    response = client.get("/no-such-route")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert "message" in body["error"]


def test_wrong_method_405_uses_error_format(client):
    response = client.delete("/charges")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"


def test_naive_paid_at_is_rejected(client):
    response = client.post(
        "/payments",
        json={
            "end_to_end_id": "E00000000202612060001",
            "amount_cents": 100,
            "paid_at": "2026-12-06T12:00:00",
        },
        headers={"Idempotency-Key": "key-naive"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_paid_at_offset_normalized_to_utc(client):
    make_charge(client)
    response = client.post(
        "/payments",
        json={
            "end_to_end_id": "E00000000202612060001",
            "charge_external_id": "charge-001",
            "payer_reference": "payer-001",
            "amount_cents": 15000,
            "paid_at": "2026-12-06T09:00:00-03:00",
        },
        headers={"Idempotency-Key": "key-offset"},
    )
    assert response.status_code == 201
    assert response.json()["paid_at"].startswith("2026-12-06T12:00:00")


def test_same_instant_different_offset_is_idempotent_replay(client):
    make_charge(client)
    first = client.post(
        "/payments",
        json={
            "end_to_end_id": "E00000000202612060001",
            "charge_external_id": "charge-001",
            "payer_reference": "payer-001",
            "amount_cents": 15000,
            "paid_at": "2026-12-06T12:00:00Z",
        },
        headers={"Idempotency-Key": "key-tz"},
    )
    replay = client.post(
        "/payments",
        json={
            "end_to_end_id": "E00000000202612060001",
            "charge_external_id": "charge-001",
            "payer_reference": "payer-001",
            "amount_cents": 15000,
            "paid_at": "2026-12-06T09:00:00-03:00",
        },
        headers={"Idempotency-Key": "key-tz"},
    )
    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]


def test_divergent_indicators_are_unambiguous(client):
    make_charge(client, external_id="c-under", amount_cents=10000, payer="p1")
    make_charge(client, external_id="c-over", amount_cents=10000, payer="p2")
    make_payment(client, charge_external_id="c-under", amount_cents=9000, payer="p1")
    make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        charge_external_id="c-over",
        amount_cents=12000,
        payer="p2",
        key="key-002",
    )
    report = client.get("/reconciliation/report").json()
    # Volume: absolute amount of divergent payments.
    assert report["divergent_payment_volume_cents"] == 21000
    assert report["divergent_cents"] == 21000  # backwards-compatible alias
    # Effective differences: signed (-1000 + 2000) and absolute (1000 + 2000).
    assert report["divergent_difference_cents"] == 1000
    assert report["divergent_difference_abs_cents"] == 3000


def test_internal_error_does_not_leak_internals(client, monkeypatch):
    from fastapi.testclient import TestClient

    from app import services
    from app.main import app

    def boom(_db):
        raise RuntimeError("secret-db-password-hunter2")

    monkeypatch.setattr(services, "reconciliation_report", boom)
    with TestClient(app, raise_server_exceptions=False) as raw_client:
        response = raw_client.get("/reconciliation/report")
    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "internal_error", "message": "internal server error"}
    }
    assert "hunter2" not in response.text

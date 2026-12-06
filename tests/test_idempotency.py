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

from tests.conftest import make_charge, make_payment


def test_create_and_get_charge(client):
    created = make_charge(client)
    assert created["status"] == "pending"
    fetched = client.get("/charges/charge-001")
    assert fetched.status_code == 200
    assert fetched.json()["external_id"] == "charge-001"


def test_duplicate_charge_external_id_is_conflict(client):
    make_charge(client)
    response = client.post(
        "/charges",
        json={
            "external_id": "charge-001",
            "payer_reference": "payer-002",
            "amount_cents": 100,
            "due_date": "2026-12-10",
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "charge_external_id_conflict"


def test_get_unknown_charge_is_structured_404(client):
    response = client.get("/charges/nope")
    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "charge_not_found", "message": "charge 'nope' not found"}
    }


def test_charge_validation_errors_are_structured(client):
    response = client.post(
        "/charges",
        json={
            "external_id": "x",
            "payer_reference": "   ",
            "amount_cents": 0,
            "due_date": "not-a-date",
        },
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    fields = {d["field"] for d in body["error"]["details"]}
    assert "body.amount_cents" in fields
    assert "body.due_date" in fields


def test_payment_validation_rejects_non_positive_amount(client):
    response = make_payment(client, amount_cents=-5)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_pagination_and_status_filter(client):
    for i in range(5):
        make_charge(client, external_id=f"charge-{i:03d}", payer=f"payer-{i}")
    make_payment(client, charge_external_id="charge-000", payer="payer-0")
    page = client.get("/charges", params={"limit": 2, "offset": 2}).json()
    assert page["total"] == 5
    assert len(page["items"]) == 2
    assert page["limit"] == 2 and page["offset"] == 2
    paid = client.get("/charges", params={"status": "paid"}).json()
    assert paid["total"] == 1
    assert paid["items"][0]["external_id"] == "charge-000"
    pending = client.get("/charges", params={"status": "pending"}).json()
    assert pending["total"] == 4


def test_invalid_pagination_is_rejected(client):
    assert client.get("/charges", params={"limit": 0}).status_code == 422
    assert client.get("/charges", params={"limit": 101}).status_code == 422

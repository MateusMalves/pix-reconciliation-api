from tests.conftest import make_charge, make_payment


def test_empty_report(client):
    report = client.get("/reconciliation/report").json()
    assert report["expected_cents"] == 0
    assert report["matched_cents"] == 0
    assert report["reconciliation_rate"] == 0.0


def test_report_totals(client):
    make_charge(client, external_id="c-paid", amount_cents=15000)
    make_charge(client, external_id="c-divergent", amount_cents=10000, payer="p2")
    make_charge(client, external_id="c-pending", amount_cents=7000, payer="p3")
    make_payment(client, charge_external_id="c-paid", amount_cents=15000)
    make_payment(
        client,
        end_to_end_id="E00000000202612060002",
        charge_external_id="c-divergent",
        amount_cents=9000,
        payer="p2",
        key="key-002",
    )
    make_payment(
        client,
        end_to_end_id="E00000000202612060003",
        charge_external_id=None,
        amount_cents=1234,
        payer="unknown",
        key="key-003",
    )
    report = client.get("/reconciliation/report").json()
    assert report["expected_cents"] == 32000
    assert report["matched_cents"] == 15000
    assert report["divergent_cents"] == 9000
    assert report["unmatched_cents"] == 1234
    assert report["pending_cents"] == 7000
    assert report["charges_by_status"]["paid"] == {"count": 1, "amount_cents": 15000}
    assert report["charges_by_status"]["divergent"]["count"] == 1
    assert report["payments_by_status"]["unmatched"]["count"] == 1
    assert report["reconciliation_rate"] == round(1 / 3, 4)


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}

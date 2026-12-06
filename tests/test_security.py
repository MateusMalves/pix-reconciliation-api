def test_api_key_required_when_configured(client, monkeypatch):
    monkeypatch.setenv("API_KEY", "test-secret-key")
    missing = client.get("/charges")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    wrong = client.get("/charges", headers={"X-API-Key": "wrong"})
    assert wrong.status_code == 401
    ok = client.get("/charges", headers={"X-API-Key": "test-secret-key"})
    assert ok.status_code == 200


def test_health_is_public_even_with_api_key(client, monkeypatch):
    monkeypatch.setenv("API_KEY", "test-secret-key")
    assert client.get("/health").status_code == 200


def test_auth_disabled_when_api_key_unset(client, monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    assert client.get("/charges").status_code == 200


def test_rate_limit_returns_structured_429(client, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "1")
    # First request may already exceed if earlier tests counted; keep
    # requesting until limited, but bound the loop.
    statuses = [client.get("/charges").status_code for _ in range(5)]
    assert 429 in statuses
    limited = client.get("/charges")
    if limited.status_code == 429:
        assert limited.json()["error"]["code"] == "rate_limited"
        assert limited.headers.get("Retry-After") == "60"


def test_role_separation_read_ingest_admin(client, monkeypatch):
    monkeypatch.setenv("API_KEY_READ", "read-key-123")
    monkeypatch.setenv("API_KEY_INGEST", "ingest-key-123")
    monkeypatch.setenv("API_KEY_ADMIN", "admin-key-123")
    read = {"X-API-Key": "read-key-123"}
    ingest = {"X-API-Key": "ingest-key-123"}
    admin = {"X-API-Key": "admin-key-123"}
    assert client.get("/charges", headers=read).status_code == 200
    charge = {
        "external_id": "charge-role",
        "payer_reference": "payer-1",
        "amount_cents": 1000,
        "due_date": "2026-12-10",
    }
    forbidden = client.post("/charges", json=charge, headers=read)
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "forbidden"
    assert client.post("/charges", json=charge, headers=ingest).status_code == 201
    assert client.get("/charges", headers=ingest).status_code == 200
    assert client.get("/audit-events", headers=ingest).status_code == 403
    assert client.get("/audit-events", headers=admin).status_code == 200
    manual = client.post(
        "/payments/1/manual-resolution",
        json={"action": "reject", "justification": "operator decision"},
        headers=ingest,
    )
    assert manual.status_code == 403
    assert client.get("/charges", headers={"X-API-Key": "nope"}).status_code == 401


def test_key_rotation_previous_key_accepted(client, monkeypatch):
    monkeypatch.setenv("API_KEY_READ", "new-read-key")
    monkeypatch.setenv("API_KEY_READ_PREVIOUS", "old-read-key")
    assert (
        client.get("/charges", headers={"X-API-Key": "new-read-key"}).status_code == 200
    )
    assert (
        client.get("/charges", headers={"X-API-Key": "old-read-key"}).status_code == 200
    )


def test_legacy_api_key_is_admin(client, monkeypatch):
    monkeypatch.setenv("API_KEY", "legacy-admin-key")
    headers = {"X-API-Key": "legacy-admin-key"}
    assert client.get("/audit-events", headers=headers).status_code == 200


def test_rate_limiter_evicts_and_purges():
    from app.security import RateLimitMiddleware

    limiter = RateLimitMiddleware(app=None, max_clients=3)
    for i in range(10):
        assert limiter.allow(f"10.0.0.{i}", limit=100, now=1000.0 + i)
    assert len(limiter._hits) == 3  # capped, LRU eviction
    # Expired entries are purged, table does not grow forever.
    assert limiter.allow("10.0.0.99", limit=100, now=1000.0 + 3600)
    assert len(limiter._hits) == 1
    # Limit enforcement still works per client.
    assert limiter.allow("10.0.0.99", limit=2, now=1000.0 + 3601)
    assert not limiter.allow("10.0.0.99", limit=2, now=1000.0 + 3602)

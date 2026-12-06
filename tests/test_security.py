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

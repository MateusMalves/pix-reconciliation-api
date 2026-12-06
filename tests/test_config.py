import pytest

from app.config import validate_production_config

VALID = {
    "ENVIRONMENT": "production",
    "DATABASE_URL": "postgresql+psycopg://pix:s3cure-real-password@db:5432/pix",
    "API_KEY_ADMIN": "admin-key-with-enough-length",
    "API_KEY_INGEST": "ingest-key-with-enough-length",
    "API_KEY_READ": "read-key-with-enough-length",
}


def test_local_and_test_env_skip_validation():
    validate_production_config({})
    validate_production_config({"ENVIRONMENT": "test"})
    validate_production_config({"ENVIRONMENT": "local"})


def test_valid_production_config_passes():
    validate_production_config(VALID)


@pytest.mark.parametrize(
    "override, fragment",
    [
        ({"DATABASE_URL": ""}, "DATABASE_URL is required"),
        ({"DATABASE_URL": "sqlite:///./x.db"}, "must be PostgreSQL"),
        (
            {"DATABASE_URL": "postgresql+psycopg://pix:pix-ci-password@db/pix"},
            "default/demo password",
        ),
        ({"API_KEY_ADMIN": ""}, "API_KEY_ADMIN"),
        ({"API_KEY_INGEST": ""}, "API_KEY_INGEST"),
        ({"API_KEY_ADMIN": "demo-local-api-key"}, "default/demo"),
        ({"API_KEY_INGEST": "short"}, "too-short"),
        ({"RATE_LIMIT_PER_MINUTE": "0"}, "RATE_LIMIT_PER_MINUTE"),
    ],
)
def test_invalid_production_config_rejected(override, fragment):
    env = {**VALID, **override}
    with pytest.raises(RuntimeError, match=fragment):
        validate_production_config(env)


def test_readiness_endpoint(client):
    assert client.get("/health").json() == {"status": "ok"}
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


@pytest.mark.parametrize(
    "override",
    [
        # Cross-role collisions: the lower key would gain the higher role.
        {"API_KEY_READ": VALID["API_KEY_ADMIN"]},
        {"API_KEY_READ": VALID["API_KEY_INGEST"]},
        {"API_KEY_INGEST": VALID["API_KEY_ADMIN"]},
        # Collisions involving rotation (*_PREVIOUS) keys.
        {"API_KEY_READ_PREVIOUS": VALID["API_KEY_ADMIN"]},
        {"API_KEY_ADMIN_PREVIOUS": VALID["API_KEY_READ"]},
        {"API_KEY_INGEST_PREVIOUS": VALID["API_KEY_READ"]},
        {
            "API_KEY_READ_PREVIOUS": "previous-shared-key-value",
            "API_KEY_ADMIN_PREVIOUS": "previous-shared-key-value",
        },
        # Legacy API_KEY acts as admin, so it collides with read too.
        {"API_KEY": VALID["API_KEY_READ"]},
        {"API_KEY_PREVIOUS": VALID["API_KEY_INGEST"]},
        # Same role current == previous defeats rotation.
        {"API_KEY_ADMIN_PREVIOUS": VALID["API_KEY_ADMIN"]},
        {"API_KEY_READ_PREVIOUS": VALID["API_KEY_READ"]},
    ],
)
def test_api_key_collisions_rejected_in_production(override):
    env = {**VALID, **override}
    with pytest.raises(RuntimeError, match="must not share the same API key"):
        validate_production_config(env)


def test_api_key_collisions_rejected_outside_production_too():
    env = {
        "ENVIRONMENT": "local",
        "API_KEY_READ": "shared-key-value-123456",
        "API_KEY_ADMIN": "shared-key-value-123456",
    }
    with pytest.raises(RuntimeError, match="must not share the same API key"):
        validate_production_config(env)


def test_distinct_rotation_keys_pass():
    env = {
        **VALID,
        "API_KEY_READ_PREVIOUS": "old-read-key-with-length",
        "API_KEY_INGEST_PREVIOUS": "old-ingest-key-with-length",
        "API_KEY_ADMIN_PREVIOUS": "old-admin-key-with-length",
    }
    validate_production_config(env)

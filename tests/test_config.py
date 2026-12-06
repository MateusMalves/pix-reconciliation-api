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

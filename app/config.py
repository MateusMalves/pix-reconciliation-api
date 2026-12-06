from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

from app.security import DEFAULT_CREDENTIALS

_PRODUCTION_VALUES = {"production", "prod"}
# Every credential env var grouped by the role it grants. A value that
# appears under two different roles would silently grant the higher
# role to the lower role's key, so any cross-role collision is a
# startup error in every environment. Duplicate values within the
# same role (e.g. current == previous) are also rejected: rotation
# must actually rotate.
_KEY_ENV_BY_ROLE = {
    "read": ("API_KEY_READ", "API_KEY_READ_PREVIOUS"),
    "ingest": ("API_KEY_INGEST", "API_KEY_INGEST_PREVIOUS"),
    "admin": (
        "API_KEY_ADMIN",
        "API_KEY_ADMIN_PREVIOUS",
        "API_KEY",
        "API_KEY_PREVIOUS",
    ),
}
_WEAK_URL_SECRETS = DEFAULT_CREDENTIALS | {
    "pix-ci-password",
    "inventory-ci-password",
    "outbox-ci-password",
    "postgres",
}


@dataclass(frozen=True)
class Settings:
    # SQLite by default so the project runs/tests without Docker.
    # Docker Compose sets DATABASE_URL to PostgreSQL.
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./pix_reconciliation.db")
    environment: str = os.getenv("ENVIRONMENT", "local")


settings = Settings()


def _api_key_collision_problems(env: Mapping[str, str]) -> list[str]:
    """Detect the same credential value configured more than once.

    Names the colliding variables, never the secret value itself.
    """
    seen: dict[str, tuple[str, str]] = {}
    problems: list[str] = []
    for role, names in _KEY_ENV_BY_ROLE.items():
        for name in names:
            value = env.get(name, "")
            if not value:
                continue
            if value in seen:
                other_role, other_name = seen[value]
                if other_role != role:
                    problems.append(
                        f"{name} ({role}) and {other_name} ({other_role}) "
                        "must not share the same API key"
                    )
                else:
                    problems.append(
                        f"{name} and {other_name} must not share the same "
                        "API key (rotation must change the value)"
                    )
            else:
                seen[value] = (role, name)
    return problems


def validate_production_config(env: Mapping[str, str] | None = None) -> None:
    """Fail fast on unsafe configuration.

    API key collisions are rejected in every environment. Local/test
    environments otherwise keep the zero-config quickstart. When
    ENVIRONMENT=production: DATABASE_URL must be explicit PostgreSQL
    (no silent SQLite fallback), API keys must be configured with real
    (non-default, sufficiently long) values, and the rate limiter must
    not be disabled.
    """
    env = os.environ if env is None else env
    collisions = _api_key_collision_problems(env)
    if env.get("ENVIRONMENT", "local").lower() not in _PRODUCTION_VALUES:
        if collisions:
            raise RuntimeError(
                "invalid API key configuration: " + "; ".join(collisions)
            )
        return
    problems: list[str] = list(collisions)

    database_url = env.get("DATABASE_URL", "")
    if not database_url:
        problems.append("DATABASE_URL is required in production")
    elif not database_url.startswith(("postgresql://", "postgresql+")):
        problems.append(
            "DATABASE_URL must be PostgreSQL in production "
            "(SQLite fallback is not allowed)"
        )
    else:
        password = urlparse(database_url).password or ""
        if password.lower() in _WEAK_URL_SECRETS:
            problems.append("DATABASE_URL uses a default/demo password")

    admin_key = env.get("API_KEY_ADMIN") or env.get("API_KEY") or ""
    ingest_key = env.get("API_KEY_INGEST") or ""
    if not admin_key:
        problems.append("API_KEY_ADMIN (or legacy API_KEY) is required in production")
    if not ingest_key:
        problems.append("API_KEY_INGEST is required in production")
    for names in _KEY_ENV_BY_ROLE.values():
        for name in names:
            value = env.get(name, "")
            if value and (value.lower() in DEFAULT_CREDENTIALS or len(value) < 16):
                problems.append(f"{name} is a default/demo or too-short credential")

    rate_limit = env.get("RATE_LIMIT_PER_MINUTE", "600")
    try:
        if int(rate_limit) <= 0:
            problems.append("RATE_LIMIT_PER_MINUTE must be > 0 in production")
    except ValueError:
        problems.append("RATE_LIMIT_PER_MINUTE must be an integer")

    if problems:
        raise RuntimeError("invalid production configuration: " + "; ".join(problems))

"""Portfolio-grade API key auth with roles, rotation and rate limiting.

Keys come from the environment only (never code, never logs):
- API_KEY_READ / API_KEY_INGEST / API_KEY_ADMIN, each optionally with a
  *_PREVIOUS twin accepted during rotation.
- Legacy API_KEY (and API_KEY_PREVIOUS) act as admin keys for backwards
  compatibility.
Roles are hierarchical: admin > ingest > read. Comparison is
constant-time (secrets.compare_digest against every configured key).
When no key is configured auth is disabled for the local quickstart;
production config validation (app.config) refuses that. /health and
/ready stay public for container healthchecks. This is not bank-grade
security and not a real Pix integration.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import OrderedDict

from fastapi import Header, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.errors import ApiError

_ROLE_LEVEL = {"read": 1, "ingest": 2, "admin": 3}
_KEY_ENV = {
    "read": ("API_KEY_READ", "API_KEY_READ_PREVIOUS"),
    "ingest": ("API_KEY_INGEST", "API_KEY_INGEST_PREVIOUS"),
    "admin": (
        "API_KEY_ADMIN",
        "API_KEY_ADMIN_PREVIOUS",
        "API_KEY",
        "API_KEY_PREVIOUS",
    ),
}
# Values that must never be accepted as production credentials.
DEFAULT_CREDENTIALS = {
    "demo-local-api-key",
    "demo",
    "change-me",
    "changeme",
    "test-secret-key",
    "secret",
    "password",
    "api-key",
}


def configured_keys() -> dict[str, list[str]]:
    """Role -> accepted keys (current + previous, for rotation)."""
    keys: dict[str, list[str]] = {}
    for role, env_names in _KEY_ENV.items():
        values = [os.environ.get(name, "") for name in env_names]
        keys[role] = [v for v in values if v]
    return keys


def any_key_configured() -> bool:
    return any(configured_keys().values())


def _role_for_key(provided: str) -> str | None:
    """Highest role whose configured key matches, constant-time per key."""
    matched: str | None = None
    for role, values in configured_keys().items():
        for expected in values:
            if secrets.compare_digest(provided, expected):
                if matched is None or _ROLE_LEVEL[role] > _ROLE_LEVEL[matched]:
                    matched = role
    return matched


def require_role(required: str):
    """FastAPI dependency enforcing a minimum role.

    401 when the key is missing/invalid, 403 when it is valid but its
    role is insufficient. No keys configured = local quickstart, allow.
    """

    def dependency(x_api_key: str = Header(default="", alias="X-API-Key")) -> None:
        if not any_key_configured():
            return
        if not x_api_key:
            raise ApiError(401, "unauthorized", "missing or invalid API key")
        role = _role_for_key(x_api_key)
        if role is None:
            raise ApiError(401, "unauthorized", "missing or invalid API key")
        if _ROLE_LEVEL[role] < _ROLE_LEVEL[required]:
            raise ApiError(
                403, "forbidden", f"this operation requires the '{required}' role"
            )

    return dependency


def require_api_key(x_api_key: str = Header(default="", alias="X-API-Key")) -> None:
    """Backwards-compatible alias: any valid key (read level)."""
    require_role("read")(x_api_key)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Fixed-window per-IP limiter, in-memory and per-instance.

    The limit is NOT shared between processes/instances; a
    multi-instance deployment belongs behind a gateway or Redis-backed
    limiter. Memory is bounded: expired entries are purged and the
    client table is capped (LRU eviction) via RATE_LIMIT_MAX_CLIENTS
    (default 10000). Limit from RATE_LIMIT_PER_MINUTE (default 600,
    0 disables).
    """

    WINDOW_SECONDS = 60.0

    def __init__(self, app, max_clients: int | None = None):
        super().__init__(app)
        self._lock = threading.Lock()
        self._hits: OrderedDict[str, list[float]] = OrderedDict()
        self._max_clients = max_clients

    @property
    def max_clients(self) -> int:
        if self._max_clients is not None:
            return self._max_clients
        return int(os.environ.get("RATE_LIMIT_MAX_CLIENTS", "10000"))

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()

    def _purge_expired(self, now: float) -> None:
        expired = [
            client
            for client, hits in self._hits.items()
            if not hits or now - hits[-1] >= self.WINDOW_SECONDS
        ]
        for client in expired:
            del self._hits[client]

    def allow(self, client: str, limit: int, now: float | None = None) -> bool:
        """Record a hit for ``client``; False when over the limit."""
        now = time.monotonic() if now is None else now
        with self._lock:
            self._purge_expired(now)
            hits = [t for t in self._hits.get(client, []) if now - t < 60]
            if len(hits) >= limit:
                self._hits[client] = hits
                self._hits.move_to_end(client)
                return False
            if client not in self._hits:
                # Bound memory: evict least-recently-seen clients.
                while len(self._hits) >= max(1, self.max_clients):
                    self._hits.popitem(last=False)
            hits.append(now)
            self._hits[client] = hits
            self._hits.move_to_end(client)
            return True

    async def dispatch(self, request: Request, call_next):
        limit = int(os.environ.get("RATE_LIMIT_PER_MINUTE", "600"))
        if limit <= 0 or request.url.path in ("/health", "/ready"):
            return await call_next(request)
        client = request.client.host if request.client else "unknown"
        if not self.allow(client, limit):
            return JSONResponse(
                status_code=429,
                content={
                    "error": {"code": "rate_limited", "message": "too many requests"}
                },
                headers={"Retry-After": "60"},
            )
        return await call_next(request)

"""Portfolio-grade API key auth and a simple rate limiter.

This is NOT bank-grade security and not a real Pix integration: it is a
single shared API key from the environment (X-API-Key header), enough to
demonstrate the boundary. When API_KEY is unset (local SQLite quickstart)
auth is disabled; any shared deployment must set it. /health stays public
for container healthchecks.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import defaultdict

from fastapi import Header, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.errors import ApiError


def require_api_key(x_api_key: str = Header(default="", alias="X-API-Key")) -> None:
    expected = os.environ.get("API_KEY", "")
    if not expected:
        return  # local quickstart only; documented in README/.env.example
    if not x_api_key or not secrets.compare_digest(x_api_key, expected):
        raise ApiError(401, "unauthorized", "missing or invalid API key")


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Fixed-window per-IP limiter (in-memory, single process).

    Limit from RATE_LIMIT_PER_MINUTE (default 600, 0 disables).
    A multi-instance deployment would move this to the gateway/Redis;
    documented as a next step in the README.
    """

    def __init__(self, app):
        super().__init__(app)
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = defaultdict(list)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()

    async def dispatch(self, request: Request, call_next):
        limit = int(os.environ.get("RATE_LIMIT_PER_MINUTE", "600"))
        if limit <= 0 or request.url.path == "/health":
            return await call_next(request)
        client = request.client.host if request.client else "unknown"
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits[client] if now - t < 60]
            if len(hits) >= limit:
                self._hits[client] = hits
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "code": "rate_limited",
                            "message": "too many requests",
                        }
                    },
                    headers={"Retry-After": "60"},
                )
            hits.append(now)
            self._hits[client] = hits
        return await call_next(request)

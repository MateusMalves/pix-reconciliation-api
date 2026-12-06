"""Structured JSON logs and per-request correlation IDs.

Logs deliberately exclude payer references, amounts and payloads:
only ids, statuses, counts and timings are recorded.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "correlation_id", default="-"
)

_SAFE_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_EXTRA_FIELDS = (
    "payment_id",
    "charge_id",
    "status",
    "status_reason",
    "examined_unmatched",
    "newly_matched",
    "newly_divergent",
    "newly_duplicate",
    "newly_ambiguous",
    "still_unmatched",
    "method",
    "path",
    "status_code",
    "duration_ms",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "correlation_id": correlation_id_var.get(),
        }
        for field in _EXTRA_FIELDS:
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        return json.dumps(payload)


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("pix_reconciliation")
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    root.propagate = False


logger = logging.getLogger("pix_reconciliation")


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Propagate or generate X-Correlation-ID; log each request once."""

    async def dispatch(self, request: Request, call_next) -> Response:
        incoming = request.headers.get("X-Correlation-ID", "")
        correlation_id = (
            incoming if _SAFE_CORRELATION_ID.match(incoming) else uuid.uuid4().hex
        )
        token = correlation_id_var.set(correlation_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            response.headers["X-Correlation-ID"] = correlation_id
            logger.info(
                "request_completed",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": duration_ms,
                },
            )
            return response
        finally:
            correlation_id_var.reset(token)

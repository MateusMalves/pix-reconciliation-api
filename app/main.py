from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import router
from app.config import validate_production_config
from app.database import init_db
from app.errors import ApiError
from app.observability import CorrelationIdMiddleware, setup_logging
from app.security import RateLimitMiddleware


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_production_config()
    init_db()
    yield


app = FastAPI(
    title="Pix Reconciliation API",
    description=(
        "Simulated Pix ingestion with real reconciliation rules: "
        "idempotency, matching, divergence and reporting. "
        "No real Pix/BCB integration."
    ),
    version="0.1.0",
    lifespan=lifespan,
)
setup_logging()
app.add_middleware(RateLimitMiddleware)
app.add_middleware(CorrelationIdMiddleware)
app.include_router(router)


def _error(status_code: int, code: str, message: str, details=None) -> JSONResponse:
    body: dict = {"error": {"code": code, "message": message}}
    if details is not None:
        body["error"]["details"] = details
    return JSONResponse(status_code=status_code, content=body)


@app.exception_handler(ApiError)
async def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
    return _error(exc.status_code, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def validation_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    details = [
        {"field": ".".join(str(p) for p in err["loc"]), "message": err["msg"]}
        for err in exc.errors()
    ]
    return _error(422, "validation_error", "request validation failed", details)


_HTTP_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    422: "validation_error",
    429: "rate_limited",
}


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    _request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Render framework errors (unknown route 404, wrong method 405, ...)
    in the same documented format as domain errors."""
    code = _HTTP_ERROR_CODES.get(exc.status_code, "http_error")
    message = exc.detail if isinstance(exc.detail, str) else "request failed"
    response = _error(exc.status_code, code, message)
    if exc.headers:
        response.headers.update(exc.headers)
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(
    _request: Request, _exc: Exception
) -> JSONResponse:
    """Last-resort handler: never leak internals to the client."""
    return _error(500, "internal_error", "internal server error")

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import services
from app.database import get_db
from app.errors import ApiError
from app.models import AuditEvent, Charge, ChargeStatus, Payment, PaymentStatus
from app.schemas import (
    AuditEventOut,
    ChargeCreate,
    ChargeOut,
    ManualResolutionIn,
    Page,
    PaymentCreate,
    PaymentOut,
    ReconciliationReport,
    ReconciliationRunResult,
)
from app.security import require_role

router = APIRouter()


def _page(db: Session, stmt, limit: int, offset: int, out_model) -> Page:
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = list(db.scalars(stmt.limit(limit).offset(offset)))
    return Page(
        items=[out_model.model_validate(row) for row in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness: process is up. Does not check dependencies."""
    return {"status": "ok"}


@router.get("/ready")
def ready(db: Session = Depends(get_db)) -> dict[str, str]:
    """Readiness: database reachable, otherwise 503 not_ready."""
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        raise ApiError(503, "not_ready", "database is not reachable") from None
    return {"status": "ready"}


@router.post(
    "/charges",
    response_model=ChargeOut,
    status_code=201,
    dependencies=[Depends(require_role("ingest"))],
)
def create_charge(payload: ChargeCreate, db: Session = Depends(get_db)):
    return services.create_charge(db, payload)


@router.get(
    "/charges", response_model=Page, dependencies=[Depends(require_role("read"))]
)
def list_charges(
    status: ChargeStatus | None = None,
    payer_reference: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = select(Charge).order_by(Charge.id)
    if status is not None:
        stmt = stmt.where(Charge.status == status)
    if payer_reference:
        stmt = stmt.where(Charge.payer_reference == payer_reference)
    return _page(db, stmt, limit, offset, ChargeOut)


@router.get(
    "/charges/{external_id}",
    response_model=ChargeOut,
    dependencies=[Depends(require_role("read"))],
)
def get_charge(external_id: str, db: Session = Depends(get_db)):
    charge = db.scalar(select(Charge).where(Charge.external_id == external_id))
    if charge is None:
        raise ApiError(404, "charge_not_found", f"charge '{external_id}' not found")
    return charge


@router.post(
    "/payments",
    response_model=PaymentOut,
    status_code=201,
    dependencies=[Depends(require_role("ingest"))],
)
def ingest_payment(
    payload: PaymentCreate,
    response: Response,
    idempotency_key: str = Header(default="", alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    payment, created = services.ingest_payment(db, payload, idempotency_key)
    if not created:
        # Idempotent replay: same resource, no new row.
        response.status_code = 200
    return payment


@router.get(
    "/payments", response_model=Page, dependencies=[Depends(require_role("read"))]
)
def list_payments(
    status: PaymentStatus | None = None,
    payer_reference: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = select(Payment).order_by(Payment.id)
    if status is not None:
        stmt = stmt.where(Payment.status == status)
    if payer_reference:
        stmt = stmt.where(Payment.payer_reference == payer_reference)
    return _page(db, stmt, limit, offset, PaymentOut)


@router.post(
    "/reconciliation/run",
    response_model=ReconciliationRunResult,
    dependencies=[Depends(require_role("ingest"))],
)
def run_reconciliation(db: Session = Depends(get_db)):
    return services.run_reconciliation(db)


@router.get(
    "/reconciliation/report",
    response_model=ReconciliationReport,
    dependencies=[Depends(require_role("read"))],
)
def reconciliation_report(db: Session = Depends(get_db)):
    return services.reconciliation_report(db)


@router.get("/metrics", dependencies=[Depends(require_role("read"))])
def metrics(db: Session = Depends(get_db)):
    return services.metrics(db)


@router.get(
    "/reconciliation/pending",
    response_model=Page,
    dependencies=[Depends(require_role("read"))],
)
def list_pending_payments(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """Operator queue: ambiguous, unmatched and divergent payments."""
    stmt = (
        select(Payment)
        .where(Payment.status.in_([PaymentStatus.UNMATCHED, PaymentStatus.DIVERGENT]))
        .order_by(Payment.id)
    )
    return _page(db, stmt, limit, offset, PaymentOut)


@router.post(
    "/payments/{payment_id}/manual-resolution",
    response_model=PaymentOut,
    dependencies=[Depends(require_role("admin"))],
)
def manual_resolution(
    payment_id: int,
    payload: ManualResolutionIn,
    db: Session = Depends(get_db),
):
    return services.manual_resolution(
        db,
        payment_id,
        payload.action,
        payload.charge_external_id,
        payload.justification,
    )


@router.get(
    "/audit-events", response_model=Page, dependencies=[Depends(require_role("admin"))]
)
def list_audit_events(
    entity_type: str | None = None,
    entity_id: int | None = None,
    event_type: str | None = None,
    correlation_id: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = select(AuditEvent).order_by(AuditEvent.id)
    if entity_type:
        stmt = stmt.where(AuditEvent.entity_type == entity_type)
    if entity_id is not None:
        stmt = stmt.where(AuditEvent.entity_id == entity_id)
    if event_type:
        stmt = stmt.where(AuditEvent.event_type == event_type)
    if correlation_id:
        stmt = stmt.where(AuditEvent.correlation_id == correlation_id)
    return _page(db, stmt, limit, offset, AuditEventOut)

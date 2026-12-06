from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import services
from app.database import get_db
from app.errors import ApiError
from app.models import Charge, ChargeStatus, Payment, PaymentStatus
from app.schemas import (
    ChargeCreate,
    ChargeOut,
    Page,
    PaymentCreate,
    PaymentOut,
    ReconciliationReport,
    ReconciliationRunResult,
)
from app.security import require_api_key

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
    return {"status": "ok"}


@router.post(
    "/charges",
    response_model=ChargeOut,
    status_code=201,
    dependencies=[Depends(require_api_key)],
)
def create_charge(payload: ChargeCreate, db: Session = Depends(get_db)):
    return services.create_charge(db, payload)


@router.get("/charges", response_model=Page, dependencies=[Depends(require_api_key)])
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
    dependencies=[Depends(require_api_key)],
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
    dependencies=[Depends(require_api_key)],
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


@router.get("/payments", response_model=Page, dependencies=[Depends(require_api_key)])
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
    dependencies=[Depends(require_api_key)],
)
def run_reconciliation(db: Session = Depends(get_db)):
    return services.run_reconciliation(db)


@router.get(
    "/reconciliation/report",
    response_model=ReconciliationReport,
    dependencies=[Depends(require_api_key)],
)
def reconciliation_report(db: Session = Depends(get_db)):
    return services.reconciliation_report(db)


@router.get("/metrics", dependencies=[Depends(require_api_key)])
def metrics(db: Session = Depends(get_db)):
    return services.metrics(db)

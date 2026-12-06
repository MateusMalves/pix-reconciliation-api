"""Reconciliation rules.

Matching is deliberately deterministic and explainable:

1. A payment that references a pending/divergent charge by external id:
   - same amount      -> payment matched, charge paid
   - different amount -> payment divergent (divergence_cents = paid - expected),
                         charge divergent (needs human review; a later exact
                         payment can still settle it)
2. A payment referencing an already-paid charge -> duplicate. The charge is
   left untouched; the money needs a refund workflow, out of scope here.
3. A payment with no reference, or referencing an unknown charge ->
   unmatched. A later reconciliation run can match it against a pending
   charge with the same payer_reference and amount, but only when that
   candidate is unambiguous (exactly one).
"""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Charge, ChargeStatus, Payment, PaymentStatus
from app.schemas import ChargeCreate, PaymentCreate


def create_charge(db: Session, payload: ChargeCreate) -> Charge:
    existing = db.scalar(
        select(Charge).where(Charge.external_id == payload.external_id)
    )
    if existing is not None:
        raise ApiError(
            409,
            "charge_external_id_conflict",
            f"a charge with external_id '{payload.external_id}' already exists",
        )
    charge = Charge(**payload.model_dump())
    db.add(charge)
    db.commit()
    db.refresh(charge)
    return charge


def _fingerprint(payload: PaymentCreate) -> str:
    canonical = json.dumps(
        payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _apply_match(payment: Payment, charge: Charge) -> None:
    payment.charge_id = charge.id
    if charge.status == ChargeStatus.PAID:
        payment.status = PaymentStatus.DUPLICATE
        payment.divergence_cents = None
    elif payment.amount_cents == charge.amount_cents:
        payment.status = PaymentStatus.MATCHED
        payment.divergence_cents = 0
        charge.status = ChargeStatus.PAID
    else:
        payment.status = PaymentStatus.DIVERGENT
        payment.divergence_cents = payment.amount_cents - charge.amount_cents
        charge.status = ChargeStatus.DIVERGENT


def _resolve_existing_payment(
    db: Session, payload: PaymentCreate, idempotency_key: str, fingerprint: str
) -> tuple[Payment, bool] | None:
    """Apply the idempotency contract against already-stored payments.

    Returns (payment, False) for a replay, raises ApiError(409) on a
    key/end_to_end_id conflict, and returns None when neither identifier
    is stored yet.
    """
    by_key = db.scalar(
        select(Payment).where(Payment.idempotency_key == idempotency_key)
    )
    if by_key is not None:
        if by_key.request_fingerprint != fingerprint:
            raise ApiError(
                409,
                "idempotency_conflict",
                "Idempotency-Key was already used with a different payload",
            )
        return by_key, False

    by_e2e = db.scalar(
        select(Payment).where(Payment.end_to_end_id == payload.end_to_end_id)
    )
    if by_e2e is not None:
        raise ApiError(
            409,
            "end_to_end_id_conflict",
            f"a payment with end_to_end_id '{payload.end_to_end_id}' already exists",
        )
    return None


def ingest_payment(
    db: Session, payload: PaymentCreate, idempotency_key: str
) -> tuple[Payment, bool]:
    """Ingest a payment. Returns (payment, created).

    Idempotency contract:
    - same Idempotency-Key + same payload  -> original payment, created=False
    - same Idempotency-Key + other payload -> 409 idempotency_conflict
    - new key but known end_to_end_id      -> 409 end_to_end_id_conflict

    Concurrency: two simultaneous requests can both pass the lookups
    before either inserts, so the unique constraints on idempotency_key
    and end_to_end_id are the real arbiters. The loser gets an
    IntegrityError on commit; it rolls back (undoing any charge status
    change from matching), re-reads the winner's row and resolves
    through the same contract above instead of surfacing a 500.
    """
    if not idempotency_key or len(idempotency_key) > 128:
        raise ApiError(
            422,
            "invalid_idempotency_key",
            "Idempotency-Key header is required (max 128 chars)",
        )
    fingerprint = _fingerprint(payload)

    existing = _resolve_existing_payment(db, payload, idempotency_key, fingerprint)
    if existing is not None:
        return existing

    payment = Payment(
        **payload.model_dump(),
        idempotency_key=idempotency_key,
        request_fingerprint=fingerprint,
        status=PaymentStatus.UNMATCHED,
    )
    if payload.charge_external_id:
        charge = db.scalar(
            select(Charge).where(Charge.external_id == payload.charge_external_id)
        )
        if charge is not None and charge.status != ChargeStatus.CANCELLED:
            _apply_match(payment, charge)
    db.add(payment)
    try:
        db.commit()
    except IntegrityError:
        # Lost a concurrent-insert race (or hit some other constraint).
        # Roll back first: the session is unusable until then, and the
        # rollback also undoes the charge mutation from _apply_match.
        db.rollback()
        existing = _resolve_existing_payment(db, payload, idempotency_key, fingerprint)
        if existing is None:
            # Not an idempotency/end_to_end_id collision; don't mask it.
            raise
        return existing
    db.refresh(payment)
    return payment, True


def run_reconciliation(db: Session) -> dict[str, int]:
    """Try to settle unmatched payments against charges created later.

    A payment matches only when there is exactly one candidate charge
    (same external id, or same payer_reference + amount). Ambiguity is
    left unmatched for human review instead of guessing.
    """
    unmatched = list(
        db.scalars(select(Payment).where(Payment.status == PaymentStatus.UNMATCHED))
    )
    result = {
        "examined_unmatched": len(unmatched),
        "newly_matched": 0,
        "newly_divergent": 0,
        "still_unmatched": 0,
    }
    for payment in unmatched:
        charge: Charge | None = None
        if payment.charge_external_id:
            charge = db.scalar(
                select(Charge).where(
                    Charge.external_id == payment.charge_external_id,
                    Charge.status.in_([ChargeStatus.PENDING, ChargeStatus.DIVERGENT]),
                )
            )
        elif payment.payer_reference:
            candidates = list(
                db.scalars(
                    select(Charge).where(
                        Charge.payer_reference == payment.payer_reference,
                        Charge.amount_cents == payment.amount_cents,
                        Charge.status == ChargeStatus.PENDING,
                    )
                )
            )
            if len(candidates) == 1:
                charge = candidates[0]
        if charge is None:
            result["still_unmatched"] += 1
            continue
        _apply_match(payment, charge)
        if payment.status == PaymentStatus.MATCHED:
            result["newly_matched"] += 1
        elif payment.status == PaymentStatus.DIVERGENT:
            result["newly_divergent"] += 1
        else:
            result["still_unmatched"] += 1
    db.commit()
    return result


def _totals(db: Session, model, status_enum) -> dict[str, dict[str, int]]:
    rows = db.execute(
        select(
            model.status,
            func.count(model.id),
            func.coalesce(func.sum(model.amount_cents), 0),
        ).group_by(model.status)
    ).all()
    totals = {status.value: {"count": 0, "amount_cents": 0} for status in status_enum}
    for status, count, amount in rows:
        key = status.value if hasattr(status, "value") else str(status)
        totals[key] = {"count": int(count), "amount_cents": int(amount)}
    return totals


def reconciliation_report(db: Session) -> dict:
    charges = _totals(db, Charge, ChargeStatus)
    payments = _totals(db, Payment, PaymentStatus)
    expected = sum(
        v["amount_cents"]
        for k, v in charges.items()
        if k != ChargeStatus.CANCELLED.value
    )
    total_charges = sum(
        v["count"] for k, v in charges.items() if k != ChargeStatus.CANCELLED.value
    )
    paid = charges[ChargeStatus.PAID.value]["count"]
    return {
        "charges_by_status": charges,
        "payments_by_status": payments,
        "expected_cents": expected,
        "matched_cents": payments[PaymentStatus.MATCHED.value]["amount_cents"],
        "divergent_cents": payments[PaymentStatus.DIVERGENT.value]["amount_cents"],
        "unmatched_cents": payments[PaymentStatus.UNMATCHED.value]["amount_cents"],
        "pending_cents": charges[ChargeStatus.PENDING.value]["amount_cents"],
        "reconciliation_rate": round(paid / total_charges, 4) if total_charges else 0.0,
    }

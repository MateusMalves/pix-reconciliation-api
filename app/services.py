"""Reconciliation rules.

Matching is deliberately deterministic and explainable:

1. A payment that references a pending/divergent charge by external id:
   - same amount and same payer (or no payer given)
                      -> payment matched, charge paid
   - different amount -> payment divergent (divergence_cents = paid - expected),
                         charge divergent (needs human review; a later exact
                         payment can still settle it)
   - payer_reference present but different from the charge's payer
                      -> payment divergent (status_reason="payer_mismatch"),
                         charge NOT settled. charge_external_id alone is
                         not sufficient identification when the payer
                         contradicts it.
2. A payment referencing an already-paid charge -> duplicate. The charge is
   left untouched; the money needs a refund workflow, out of scope here.
3. A payment with no reference, or referencing an unknown charge ->
   unmatched at ingestion. A later reconciliation run first retries the
   external id (the charge may have been created later); failing that, it
   may fall back to payer_reference + amount_cents, but only when exactly
   one open candidate exists. Ambiguity stays unmatched for human review.

Concurrent settlement: charge rows are locked with SELECT ... FOR UPDATE
on PostgreSQL, and every charge status transition is an atomic conditional
UPDATE ... WHERE status IN (pending, divergent) whose rowcount is checked.
Two transactions therefore cannot both settle the same charge: the loser
observes rowcount 0 (or the paid status under the lock) and its payment is
recorded as duplicate instead of settling twice.
"""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Charge, ChargeStatus, Payment, PaymentStatus
from app.observability import logger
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
    try:
        db.commit()
    except IntegrityError:
        # Concurrent create with the same external_id: the unique
        # constraint arbitrated; report the same 409 as the pre-check.
        db.rollback()
        raise ApiError(
            409,
            "charge_external_id_conflict",
            f"a charge with external_id '{payload.external_id}' already exists",
        ) from None
    db.refresh(charge)
    logger.info("charge_created", extra={"charge_id": charge.id})
    return charge


def _fingerprint(payload: PaymentCreate) -> str:
    canonical = json.dumps(
        payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


_OPEN_CHARGE_STATUSES = (ChargeStatus.PENDING, ChargeStatus.DIVERGENT)


def _locked_charge_stmt(**filters):
    """SELECT a charge, locking its row where the dialect supports it.

    PostgreSQL gets SELECT ... FOR UPDATE, serializing concurrent
    settlement attempts on the same charge. SQLite has no row locks
    (it locks the whole database on write), so the clause is omitted
    there and the atomic conditional update below is the guard.
    """
    stmt = select(Charge)
    for field, value in filters.items():
        stmt = stmt.where(getattr(Charge, field) == value)
    return stmt


def _get_charge_for_update(db: Session, **filters) -> Charge | None:
    stmt = _locked_charge_stmt(**filters)
    if db.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    return db.scalar(stmt)


def _transition_charge(db: Session, charge: Charge, new_status: ChargeStatus) -> bool:
    """Atomically move an open charge to ``new_status``.

    The UPDATE only applies while the charge is still pending/divergent,
    so exactly one concurrent transaction can win the transition.
    Returns False when another transaction already settled/cancelled it.
    """
    result = db.execute(
        update(Charge)
        .where(Charge.id == charge.id, Charge.status.in_(_OPEN_CHARGE_STATUSES))
        .values(status=new_status)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 1:
        charge.status = new_status
        return True
    db.expire(charge)
    return False


def _apply_match(db: Session, payment: Payment, charge: Charge) -> None:
    payment.charge_id = charge.id
    if charge.status == ChargeStatus.PAID:
        payment.status = PaymentStatus.DUPLICATE
        payment.divergence_cents = None
        payment.status_reason = "already_settled"
        return
    if (
        payment.payer_reference is not None
        and payment.payer_reference != charge.payer_reference
    ):
        # A valid external id contradicted by a different payer must not
        # settle someone else's charge.
        payment.status = PaymentStatus.DIVERGENT
        payment.divergence_cents = payment.amount_cents - charge.amount_cents
        payment.status_reason = "payer_mismatch"
        if not _transition_charge(db, charge, ChargeStatus.DIVERGENT):
            payment.status = PaymentStatus.DUPLICATE
            payment.divergence_cents = None
            payment.status_reason = "already_settled"
        return
    if payment.amount_cents == charge.amount_cents:
        if _transition_charge(db, charge, ChargeStatus.PAID):
            payment.status = PaymentStatus.MATCHED
            payment.divergence_cents = 0
            payment.status_reason = None
        else:
            # Lost the settlement race: another payment settled it first.
            payment.status = PaymentStatus.DUPLICATE
            payment.divergence_cents = None
            payment.status_reason = "already_settled"
    else:
        payment.status = PaymentStatus.DIVERGENT
        payment.divergence_cents = payment.amount_cents - charge.amount_cents
        payment.status_reason = "amount_mismatch"
        if not _transition_charge(db, charge, ChargeStatus.DIVERGENT):
            payment.status = PaymentStatus.DUPLICATE
            payment.divergence_cents = None
            payment.status_reason = "already_settled"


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
        charge = _get_charge_for_update(db, external_id=payload.charge_external_id)
        if charge is not None and charge.status != ChargeStatus.CANCELLED:
            _apply_match(db, payment, charge)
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
    logger.info(
        "payment_ingested",
        extra={
            "payment_id": payment.id,
            "charge_id": payment.charge_id,
            "status": payment.status.value,
            "status_reason": payment.status_reason,
        },
    )
    return payment, True


def run_reconciliation(db: Session) -> dict[str, int]:
    """Try to settle unmatched payments against charges created later.

    Order per payment: (1) the referenced charge_external_id, if it now
    exists and is open; (2) fallback by payer_reference + amount_cents,
    only when exactly one open candidate exists. Ambiguity (or no
    candidate) stays unmatched for human review instead of guessing.
    The whole run is one transaction: either every match in the run is
    committed or none is.
    """
    unmatched = list(
        db.scalars(
            select(Payment)
            .where(Payment.status == PaymentStatus.UNMATCHED)
            .order_by(Payment.id)
        )
    )
    result = {
        "examined_unmatched": len(unmatched),
        "newly_matched": 0,
        "newly_divergent": 0,
        "still_unmatched": 0,
    }
    try:
        for payment in unmatched:
            charge: Charge | None = None
            if payment.charge_external_id:
                candidate = _get_charge_for_update(
                    db, external_id=payment.charge_external_id
                )
                if candidate is not None and candidate.status in _OPEN_CHARGE_STATUSES:
                    charge = candidate
            if charge is None and payment.payer_reference:
                candidates = list(
                    db.scalars(
                        select(Charge)
                        .where(
                            Charge.payer_reference == payment.payer_reference,
                            Charge.amount_cents == payment.amount_cents,
                            Charge.status.in_(_OPEN_CHARGE_STATUSES),
                        )
                        .order_by(Charge.id)
                        .limit(2)
                    )
                )
                if len(candidates) == 1:
                    charge = _get_charge_for_update(db, id=candidates[0].id)
            if charge is None:
                result["still_unmatched"] += 1
                continue
            _apply_match(db, payment, charge)
            if payment.status == PaymentStatus.MATCHED:
                result["newly_matched"] += 1
            elif payment.status == PaymentStatus.DIVERGENT:
                result["newly_divergent"] += 1
            else:
                result["still_unmatched"] += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    logger.info("reconciliation_run", extra=result)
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
    divergent_volume = payments[PaymentStatus.DIVERGENT.value]["amount_cents"]
    difference_signed, difference_abs = db.execute(
        select(
            func.coalesce(func.sum(Payment.divergence_cents), 0),
            func.coalesce(func.sum(func.abs(Payment.divergence_cents)), 0),
        ).where(Payment.status == PaymentStatus.DIVERGENT)
    ).one()
    return {
        "charges_by_status": charges,
        "payments_by_status": payments,
        "expected_cents": expected,
        "matched_cents": payments[PaymentStatus.MATCHED.value]["amount_cents"],
        "divergent_cents": divergent_volume,
        "divergent_payment_volume_cents": divergent_volume,
        "divergent_difference_cents": int(difference_signed),
        "divergent_difference_abs_cents": int(difference_abs),
        "unmatched_cents": payments[PaymentStatus.UNMATCHED.value]["amount_cents"],
        "pending_cents": charges[ChargeStatus.PENDING.value]["amount_cents"],
        "reconciliation_rate": round(paid / total_charges, 4) if total_charges else 0.0,
    }


def metrics(db: Session) -> dict:
    """Current counters by status (derived from the database, so they
    are exact across restarts and workers)."""
    charges = _totals(db, Charge, ChargeStatus)
    payments = _totals(db, Payment, PaymentStatus)
    return {
        "payments": {k: v["count"] for k, v in payments.items()},
        "charges": {k: v["count"] for k, v in charges.items()},
    }

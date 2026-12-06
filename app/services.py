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
3. A payment with no reference, or referencing a charge that does not
   exist, is unmatched at ingestion. A later reconciliation run first
   retries the external id (the charge may have been created later).
   The payer_reference + amount_cents fallback is allowed ONLY when the
   referenced charge does not exist (or no reference was given): if the
   referenced charge exists but is already paid or cancelled, the
   payment is duplicate/divergent against THAT charge and must never be
   redirected to a different charge that happens to share payer+amount.
   Fallback with exactly one open candidate reconciles; multiple
   candidates are marked ambiguous (status_reason="ambiguous_match");
   none stays unmatched.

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

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit
from app.errors import ApiError
from app.models import Charge, ChargeStatus, Payment, PaymentStatus
from app.observability import logger
from app.schemas import ChargeCreate, PaymentCreate


def create_charge(db: Session, payload: ChargeCreate, origin: str = "api") -> Charge:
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
        db.flush()
        audit.record(
            db,
            entity_type="charge",
            entity_id=charge.id,
            event_type="charge_created",
            new_state=charge.status.value,
            origin=origin,
            details={"external_id": charge.external_id},
        )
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


def _get_payment_for_update(db: Session, payment_id: int) -> Payment | None:
    """SELECT a payment, locking its row where the dialect supports it.

    Manual interventions lock the payment row FIRST and the charge row
    second (consistent ordering everywhere in manual_resolution), so
    two simultaneous interventions on the same payment serialize: the
    loser re-reads the winner's committed state and is rejected by the
    status check instead of overwriting the link. populate_existing
    forces a fresh read of an already-loaded instance (SQLite has no
    row locks, so the fresh status check is the guard there).
    """
    stmt = (
        select(Payment)
        .where(Payment.id == payment_id)
        .execution_options(populate_existing=True)
    )
    if db.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    return db.scalar(stmt)


def _maybe_reset_divergent_charge(
    db: Session, charge: Charge, exclude_payment_id: int
) -> None:
    """Return a divergent charge to pending only when no other
    divergent payment remains associated with it."""
    if charge.status != ChargeStatus.DIVERGENT:
        return
    remaining = db.scalar(
        select(func.count())
        .select_from(Payment)
        .where(
            Payment.charge_id == charge.id,
            Payment.status == PaymentStatus.DIVERGENT,
            Payment.id != exclude_payment_id,
        )
    )
    if remaining:
        return
    result = db.execute(
        update(Charge)
        .where(Charge.id == charge.id, Charge.status == ChargeStatus.DIVERGENT)
        .values(status=ChargeStatus.PENDING)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 1:
        charge.status = ChargeStatus.PENDING
    else:
        db.expire(charge)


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


def _apply_match_rules(db: Session, payment: Payment, charge: Charge) -> None:
    payment.charge_id = charge.id
    if charge.status == ChargeStatus.CANCELLED:
        payment.status = PaymentStatus.DIVERGENT
        payment.divergence_cents = payment.amount_cents - charge.amount_cents
        payment.status_reason = "charge_cancelled"
        return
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


def _apply_match(
    db: Session, payment: Payment, charge: Charge, origin: str = "api"
) -> None:
    """Apply matching rules and record the outcome in the audit trail."""
    prev_payment_state = payment.status.value
    prev_charge_state = charge.status.value
    if payment.id is not None:
        audit.record(
            db,
            entity_type="payment",
            entity_id=payment.id,
            event_type="charge_located",
            previous_state=prev_payment_state,
            origin=origin,
            details={"charge_id": charge.id, "external_id": charge.external_id},
        )
    _apply_match_rules(db, payment, charge)
    if payment.id is None:
        return
    outcome_event = {
        PaymentStatus.MATCHED: "payment_reconciled",
        PaymentStatus.DIVERGENT: "divergence_identified",
        PaymentStatus.DUPLICATE: "duplicate_payment",
    }.get(payment.status, "state_changed")
    audit.record(
        db,
        entity_type="payment",
        entity_id=payment.id,
        event_type=outcome_event,
        previous_state=prev_payment_state,
        new_state=payment.status.value,
        origin=origin,
        details={
            "charge_id": charge.id,
            "status_reason": payment.status_reason,
            "divergence_cents": payment.divergence_cents,
        },
    )
    if charge.status.value != prev_charge_state:
        audit.record(
            db,
            entity_type="charge",
            entity_id=charge.id,
            event_type="state_changed",
            previous_state=prev_charge_state,
            new_state=charge.status.value,
            origin=origin,
            details={"payment_id": payment.id},
        )


def _resolve_existing_payment(
    db: Session, payload: PaymentCreate, idempotency_key: str, fingerprint: str
) -> tuple[Payment, bool] | None:
    """Apply the idempotency contract against already-stored payments.

    Returns (payment, False) for a replay, raises ApiError(409) on a
    key/end_to_end_id conflict, and returns None when neither identifier
    is stored yet.

    Both identifiers are fetched in ONE statement on purpose. With two
    separate SELECTs under READ COMMITTED, a concurrent winner can
    commit between the key lookup (miss) and the end_to_end_id lookup
    (hit), and the loser would wrongly raise end_to_end_id_conflict
    instead of replaying its own key. A single statement sees one
    snapshot: either the winner is fully visible (and the key match
    takes priority over the end_to_end_id match) or it is not visible
    at all, in which case the unique constraints arbitrate at insert
    time and the post-rollback re-read resolves the replay.
    populate_existing forces fresh column values if the row is already
    in the session identity map.
    """
    candidates = list(
        db.scalars(
            select(Payment)
            .where(
                or_(
                    Payment.idempotency_key == idempotency_key,
                    Payment.end_to_end_id == payload.end_to_end_id,
                )
            )
            .execution_options(populate_existing=True)
        )
    )
    by_key = next((p for p in candidates if p.idempotency_key == idempotency_key), None)
    if by_key is not None:
        if by_key.request_fingerprint != fingerprint:
            raise ApiError(
                409,
                "idempotency_conflict",
                "Idempotency-Key was already used with a different payload",
            )
        return by_key, False

    if candidates:
        raise ApiError(
            409,
            "end_to_end_id_conflict",
            f"a payment with end_to_end_id '{payload.end_to_end_id}' already exists",
        )
    return None


def _record_replay(db: Session, payment: Payment, origin: str) -> None:
    audit.record(
        db,
        entity_type="payment",
        entity_id=payment.id,
        event_type="idempotency_replay",
        previous_state=payment.status.value,
        new_state=payment.status.value,
        origin=origin,
    )
    db.commit()


def ingest_payment(
    db: Session,
    payload: PaymentCreate,
    idempotency_key: str,
    origin: str = "api",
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
        _record_replay(db, existing[0], origin)
        return existing

    payment = Payment(
        **payload.model_dump(),
        idempotency_key=idempotency_key,
        request_fingerprint=fingerprint,
        status=PaymentStatus.UNMATCHED,
    )
    db.add(payment)
    try:
        db.flush()
        audit.record(
            db,
            entity_type="payment",
            entity_id=payment.id,
            event_type="payment_received",
            new_state=payment.status.value,
            origin=origin,
            details={"end_to_end_id": payment.end_to_end_id},
        )
        if payload.charge_external_id:
            charge = _get_charge_for_update(db, external_id=payload.charge_external_id)
            if charge is not None:
                # Existing reference (open, paid or cancelled) always
                # binds the payment to that charge; fallback never applies.
                _apply_match(db, payment, charge, origin=origin)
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
        _record_replay(db, existing[0], origin)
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


def run_reconciliation(
    db: Session, origin: str = "reconciliation_run"
) -> dict[str, int]:
    """Try to settle unmatched payments against charges created later.

    Per payment, in order:
    1. Referenced charge exists -> bind to it whatever its status
       (open: match/diverge; paid: duplicate; cancelled: divergent).
       The fallback must NEVER redirect such a payment elsewhere.
    2. Reference absent/nonexistent -> fallback by
       payer_reference + amount_cents over open charges: exactly one
       candidate reconciles, multiple are marked ambiguous, none stays
       unmatched.
    The whole run is one transaction: either every change in the run
    is committed or none is.

    Payments an operator explicitly rejected (status_reason=
    "manual_rejected") are skipped: the original charge_external_id is
    preserved for audit, but automatic reconciliation must never undo
    the operator's decision by re-associating it. Only an explicit
    manual "reopen" (or a manual assign) makes it eligible again.
    """
    unmatched_stmt = (
        select(Payment)
        .where(Payment.status == PaymentStatus.UNMATCHED)
        .order_by(Payment.id)
    )
    if db.get_bind().dialect.name == "postgresql":
        # Same lock ordering as manual_resolution: payment, then charge.
        unmatched_stmt = unmatched_stmt.with_for_update()
    unmatched = list(db.scalars(unmatched_stmt))
    result = {
        "examined_unmatched": len(unmatched),
        "newly_matched": 0,
        "newly_divergent": 0,
        "newly_duplicate": 0,
        "newly_ambiguous": 0,
        "still_unmatched": 0,
    }
    try:
        for payment in unmatched:
            if payment.status_reason == "manual_rejected":
                result["still_unmatched"] += 1
                continue
            charge: Charge | None = None
            referenced_exists = False
            if payment.charge_external_id:
                candidate = _get_charge_for_update(
                    db, external_id=payment.charge_external_id
                )
                if candidate is not None:
                    referenced_exists = True
                    charge = candidate
            if charge is None and not referenced_exists and payment.payer_reference:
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
                elif len(candidates) > 1:
                    payment.status_reason = "ambiguous_match"
                    audit.record(
                        db,
                        entity_type="payment",
                        entity_id=payment.id,
                        event_type="divergence_identified",
                        previous_state=payment.status.value,
                        new_state=payment.status.value,
                        origin=origin,
                        details={"status_reason": "ambiguous_match"},
                    )
                    result["newly_ambiguous"] += 1
                    result["still_unmatched"] += 1
                    continue
            if charge is None:
                if payment.status_reason == "ambiguous_match":
                    payment.status_reason = None
                result["still_unmatched"] += 1
                continue
            _apply_match(db, payment, charge, origin=origin)
            if payment.status == PaymentStatus.MATCHED:
                result["newly_matched"] += 1
            elif payment.status == PaymentStatus.DIVERGENT:
                result["newly_divergent"] += 1
            elif payment.status == PaymentStatus.DUPLICATE:
                result["newly_duplicate"] += 1
            else:
                result["still_unmatched"] += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    logger.info("reconciliation_run", extra=result)
    return result


def manual_resolution(
    db: Session,
    payment_id: int,
    action: str,
    charge_external_id: str | None,
    justification: str,
    origin: str = "manual",
) -> Payment:
    """Operator intervention on an unmatched/divergent payment.

    Every action requires a justification and writes audit events in the
    same transaction as the state change. The payment row is locked
    before any charge row (consistent ordering), so simultaneous
    interventions on the same payment serialize and only one wins.

    "reject" unlinks the payment and marks it manual_rejected: the
    original charge_external_id is preserved for audit, but automatic
    reconciliation skips it until an operator explicitly "reopen"s it
    (or assigns it manually).
    """
    payment = _get_payment_for_update(db, payment_id)
    if payment is None:
        raise ApiError(404, "payment_not_found", f"payment {payment_id} not found")
    if payment.status in (PaymentStatus.MATCHED, PaymentStatus.DUPLICATE):
        raise ApiError(
            409,
            "payment_not_resolvable",
            f"payment in status '{payment.status.value}' cannot be manually resolved",
        )
    prev_payment_state = payment.status.value
    try:
        if action == "assign":
            if not charge_external_id:
                raise ApiError(
                    422, "charge_required", "charge_external_id is required to assign"
                )
            charge = _get_charge_for_update(db, external_id=charge_external_id)
            if charge is None:
                raise ApiError(
                    404, "charge_not_found", f"charge '{charge_external_id}' not found"
                )
            if charge.status not in _OPEN_CHARGE_STATUSES:
                raise ApiError(
                    409,
                    "charge_not_open",
                    f"charge '{charge_external_id}' is {charge.status.value}",
                )
            prev_charge_state = charge.status.value
            payment.charge_id = charge.id
            if payment.amount_cents == charge.amount_cents:
                if not _transition_charge(db, charge, ChargeStatus.PAID):
                    raise ApiError(409, "charge_not_open", "charge was just settled")
                payment.status = PaymentStatus.MATCHED
                payment.divergence_cents = 0
                payment.status_reason = None
            else:
                _transition_charge(db, charge, ChargeStatus.DIVERGENT)
                payment.status = PaymentStatus.DIVERGENT
                payment.divergence_cents = payment.amount_cents - charge.amount_cents
                payment.status_reason = "manual_amount_mismatch"
            audit.record(
                db,
                entity_type="payment",
                entity_id=payment.id,
                event_type="manual_reconciliation",
                previous_state=prev_payment_state,
                new_state=payment.status.value,
                origin=origin,
                details={
                    "charge_id": charge.id,
                    "justification": justification,
                    "status_reason": payment.status_reason,
                },
            )
            if charge.status.value != prev_charge_state:
                audit.record(
                    db,
                    entity_type="charge",
                    entity_id=charge.id,
                    event_type="state_changed",
                    previous_state=prev_charge_state,
                    new_state=charge.status.value,
                    origin=origin,
                    details={"payment_id": payment.id, "justification": justification},
                )
        elif action == "accept_divergence":
            if payment.status != PaymentStatus.DIVERGENT or payment.charge_id is None:
                raise ApiError(
                    409,
                    "no_divergence_to_accept",
                    "only a divergent payment linked to a charge can be accepted",
                )
            charge = _get_charge_for_update(db, id=payment.charge_id)
            if charge is None or charge.status not in _OPEN_CHARGE_STATUSES:
                raise ApiError(409, "charge_not_open", "linked charge is not open")
            prev_charge_state = charge.status.value
            if not _transition_charge(db, charge, ChargeStatus.PAID):
                raise ApiError(409, "charge_not_open", "charge was just settled")
            payment.status_reason = "manual_accepted_divergence"
            audit.record(
                db,
                entity_type="payment",
                entity_id=payment.id,
                event_type="manual_reconciliation",
                previous_state=prev_payment_state,
                new_state=payment.status.value,
                origin=origin,
                details={
                    "charge_id": charge.id,
                    "justification": justification,
                    "status_reason": payment.status_reason,
                    "divergence_cents": payment.divergence_cents,
                },
            )
            audit.record(
                db,
                entity_type="charge",
                entity_id=charge.id,
                event_type="state_changed",
                previous_state=prev_charge_state,
                new_state=charge.status.value,
                origin=origin,
                details={"payment_id": payment.id, "justification": justification},
            )
        elif action == "reject":
            charge = None
            prev_charge_state = None
            if payment.charge_id is not None:
                charge = _get_charge_for_update(db, id=payment.charge_id)
                if charge is not None:
                    prev_charge_state = charge.status.value
                    # Only reset to pending when no other divergent
                    # payment remains associated with this charge.
                    _maybe_reset_divergent_charge(db, charge, payment.id)
            rejected_charge_id = payment.charge_id
            payment.charge_id = None
            payment.status = PaymentStatus.UNMATCHED
            payment.divergence_cents = None
            # charge_external_id is intentionally preserved for audit;
            # run_reconciliation skips manual_rejected payments, so the
            # rejected association is not silently recreated.
            payment.status_reason = "manual_rejected"
            audit.record(
                db,
                entity_type="payment",
                entity_id=payment.id,
                event_type="manual_rejection",
                previous_state=prev_payment_state,
                new_state=payment.status.value,
                origin=origin,
                details={
                    "justification": justification,
                    "rejected_charge_id": rejected_charge_id,
                    "charge_external_id": payment.charge_external_id,
                },
            )
            if charge is not None and charge.status.value != prev_charge_state:
                audit.record(
                    db,
                    entity_type="charge",
                    entity_id=charge.id,
                    event_type="state_changed",
                    previous_state=prev_charge_state,
                    new_state=charge.status.value,
                    origin=origin,
                    details={"payment_id": payment.id, "justification": justification},
                )
        elif action == "reopen":
            if not (
                payment.status == PaymentStatus.UNMATCHED
                and payment.status_reason == "manual_rejected"
            ):
                raise ApiError(
                    409,
                    "nothing_to_reopen",
                    "only a manually rejected payment can be reopened",
                )
            payment.status_reason = None
            audit.record(
                db,
                entity_type="payment",
                entity_id=payment.id,
                event_type="manual_reopen",
                previous_state=prev_payment_state,
                new_state=payment.status.value,
                origin=origin,
                details={
                    "justification": justification,
                    "charge_external_id": payment.charge_external_id,
                },
            )
        else:  # pragma: no cover - schema restricts the literal
            raise ApiError(422, "invalid_action", f"unknown action '{action}'")
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(payment)
    return payment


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

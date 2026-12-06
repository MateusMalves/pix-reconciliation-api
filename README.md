# Pix Reconciliation API

API de reconciliação de pagamentos Pix: cadastro de cobranças esperadas,
ingestão idempotente de pagamentos recebidos, matching automático
(exato, divergente, sem match, duplicado), relatório de reconciliação,
métricas e logs estruturados.

> English summary: a mid-level Python + database portfolio project.
> FastAPI + SQLAlchemy + Alembic, PostgreSQL via Docker Compose, SQLite
> fallback for tests/local runs. Payment ingestion is **simulated
> through the API** — there is no real Pix/BCB/PSP integration, and no
> real money moves. All data in examples/seeds is fictional.

## Architecture

```mermaid
flowchart LR
    client[Client] -->|HTTP + X-API-Key + Idempotency-Key| api[FastAPI app/api.py]
    api --> mw[Middleware: correlation ID, rate limit]
    api --> svc[Services app/services.py<br/>reconciliation rules]
    svc --> orm[SQLAlchemy app/models.py]
    orm --> pg[(PostgreSQL<br/>Docker Compose / CI)]
    orm --> lite[(SQLite<br/>local + fast tests)]
    alembic[Alembic migrations] --> pg
    alembic --> lite
```

Design decisions worth noticing:

- **Money is integer cents** (`amount_cents`) everywhere. Never float.
  The database enforces `amount_cents > 0` with check constraints, plus
  unique constraints and foreign keys — invariants live in the DB, not
  only in Python.
- **Idempotency-Key is required** on payment ingestion (see contract
  below). Concurrent duplicates are handled: unique constraints
  arbitrate the race, the loser rolls back, re-reads the winner's row
  and resolves as replay or 409 instead of failing with a 500.
- **Concurrent settlement cannot double-settle a charge**: charge rows
  are locked with `SELECT ... FOR UPDATE` on PostgreSQL and every
  status transition is an atomic conditional
  `UPDATE ... WHERE status IN (pending, divergent)` with rowcount
  checked. The losing payment is recorded as `duplicate`.
- **Payer integrity**: a valid `charge_external_id` contradicted by a
  different `payer_reference` does **not** settle the charge; the
  payment is `divergent` with `status_reason="payer_mismatch"`.
- **Reconciliation fallback**: unknown references stay `unmatched` at
  ingestion. A reconciliation run retries the external id, then falls
  back to `payer_reference + amount_cents` only when exactly one open
  candidate exists. The fallback applies **only** when the referenced
  charge does not exist (or no reference was given): a payment
  referencing an existing paid charge is `duplicate`, and one
  referencing a cancelled charge is `divergent`
  (`status_reason="charge_cancelled"`) — it is never redirected to a
  different charge sharing payer+amount. Multiple fallback candidates
  are marked `status_reason="ambiguous_match"` for human review.
- **Immutable audit trail**: every payment received, idempotency
  replay, charge located, reconciliation, divergence, duplicate,
  manual intervention and state change appends an `audit_events` row
  (entity, event type, previous/new state, UTC timestamp, origin,
  correlation id, JSON details without secrets). Rows are never
  updated or deleted: ORM guards plus database triggers (migration
  0003; PostgreSQL and SQLite) block even bulk SQL updates/deletes.
  Query them via `GET /audit-events`.
- **Manual divergence resolution**: `GET /reconciliation/pending` is
  the operator queue (ambiguous/unmatched/divergent);
  `POST /payments/{id}/manual-resolution` with `assign`,
  `accept_divergence`, `reject` or `reopen` plus a mandatory
  justification resolves it, validated against settled/cancelled
  charges, always audited. A `reject` is persistent: the original
  `charge_external_id` is kept for audit, but automatic reconciliation
  skips `manual_rejected` payments until an operator explicitly
  `reopen`s them (or assigns them manually). Rejecting one of several
  divergent payments keeps the charge `divergent` while others remain.
  Interventions lock the payment row before the charge row, so
  simultaneous interventions on the same payment serialize.
- **Transactions are explicit**: payment + charge changes commit
  atomically; a reconciliation run is a single transaction (all or
  nothing); failed requests roll back.
- **Timestamps must carry a timezone** and are normalized to UTC.
  Naive timestamps are rejected with 422.
- **Structured errors everywhere**, including framework 404/405 and
  unexpected 500s (which never leak internals):
  `{"error": {"code": "...", "message": "...", "details": [...]}}`.

### Payment flow

```mermaid
flowchart TD
    A[POST /payments] --> B{Idempotency-Key known?}
    B -->|same payload| C[200 replay, original payment]
    B -->|different payload| D[409 idempotency_conflict]
    B -->|new| E{Charge referenced and open?}
    E -->|no / unknown| F[unmatched]
    E -->|already paid| G[duplicate]
    E -->|payer diverges| H[divergent: payer_mismatch]
    E -->|exact amount| I[matched, charge paid]
    E -->|different amount| J[divergent: amount_mismatch]
    F --> K[POST /reconciliation/run<br/>external id, else unique payer+amount]
```

### State diagrams

Charge states:

```mermaid
stateDiagram-v2
    [*] --> pending: charge created
    pending --> paid: exact payment, payer ok / manual assign / accepted divergence
    pending --> divergent: amount or payer mismatch
    divergent --> paid: later exact payment / manual resolution
    divergent --> divergent: another divergent payment
    divergent --> pending: manual rejection of the association
    pending --> cancelled: (reserved, no endpoint yet)
    divergent --> cancelled: (reserved, no endpoint yet)
```

Payment states:

```mermaid
stateDiagram-v2
    [*] --> matched: exact match at ingestion
    [*] --> divergent: amount/payer mismatch, cancelled charge
    [*] --> duplicate: referenced charge already settled
    [*] --> unmatched: unknown/no reference
    unmatched --> matched: reconciliation run / manual assign
    unmatched --> divergent: run finds cancelled charge / manual assign with different amount
    unmatched --> duplicate: run finds referenced charge settled
    unmatched --> unmatched: ambiguous fallback (status_reason=ambiguous_match)
    divergent --> unmatched: manual rejection
    divergent --> divergent: manual accepted divergence (charge paid)
```

Forbidden transitions (enforced in code and, where applicable, by DB
constraints):

- `paid --> anything` and `cancelled --> anything`: terminal charge
  states; a payment referencing them is duplicate/divergent against
  that charge and is never redirected to another charge.
- `matched --> anything` and `duplicate --> anything`: terminal
  payment states; manual resolution returns 409.
- Settling a charge twice: conditional UPDATE + row lock, loser
  becomes `duplicate`.
- Manual assign to a paid/cancelled charge: 409 `charge_not_open`.
- Fallback reconciliation when the referenced charge exists: never.

Operations runbook: [docs/operations.md](docs/operations.md).
Load probe results: [docs/performance.md](docs/performance.md).

## Run with Docker Compose (PostgreSQL)

```bash
docker compose up --build
# API on http://localhost:8000  (docs at /docs)
```

Compose sets a demo-only local API key (`demo-local-api-key`) and runs
Alembic migrations on startup against PostgreSQL. Never reuse those
demo credentials outside local development.

## Run without Docker (SQLite)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Optional fictional demo data (safe to re-run):

```bash
python -m scripts.seed_demo
```

## Schema migrations (Alembic)

PostgreSQL schema evolution is migration-driven; the app runs
`alembic upgrade head` on startup when `DATABASE_URL` is PostgreSQL.
SQLite local runs use metadata `create_all` for convenience, but the
same schema is produced by migrations (verified by tests and CI):

```bash
DATABASE_URL=postgresql+psycopg://... alembic upgrade head
alembic revision --autogenerate -m "describe change"   # then review it
alembic downgrade -1                                    # reversible
```

## API contract

Auth: role-scoped API keys in header `X-API-Key` —
`API_KEY_READ` (GET endpoints), `API_KEY_INGEST` (charges, payments,
reconciliation run), `API_KEY_ADMIN` (manual resolution, audit trail);
admin > ingest > read, 401 missing/invalid, 403 insufficient role.
Each key accepts a `*_PREVIOUS` twin during rotation; legacy `API_KEY`
acts as admin (Compose sets a demo one). Startup rejects any credential
value reused across roles (including `*_PREVIOUS` and legacy keys), so a
read key can never silently carry admin privileges. No keys = auth
disabled for the local quickstart only; production validation refuses
that.
`GET /health` and `GET /ready` are public. Every response carries
`X-Correlation-ID` (propagated from the request when valid).

| Endpoint | Success | Notes |
| --- | --- | --- |
| `GET /health` | 200 | public, no auth |
| `POST /charges` | 201 | 409 if `external_id` exists |
| `GET /charges?status=&payer_reference=&limit=&offset=` | 200 | page, `limit` 1–100 |
| `GET /charges/{external_id}` | 200 | 404 `charge_not_found` |
| `POST /payments` | 201 created / 200 replay | requires `Idempotency-Key` |
| `GET /payments?status=&payer_reference=&limit=&offset=` | 200 | page, `limit` 1–100 |
| `POST /reconciliation/run` | 200 | one transaction, counts returned |
| `GET /reconciliation/report` | 200 | totals, see indicators below |
| `GET /metrics` | 200 | counts by payment/charge status |
| `GET /reconciliation/pending` | 200 | operator queue (read) |
| `POST /payments/{id}/manual-resolution` | 200 | admin; justification required |
| `GET /audit-events?entity_type=&entity_id=&event_type=&correlation_id=` | 200 | admin; append-only trail |
| `GET /ready` | 200 / 503 | readiness: database reachable |

HTTP codes by scenario: 200 ok/replay, 201 created, 401 missing/invalid
API key, 404 unknown route/charge, 405 wrong method, 409 idempotency /
end-to-end / charge conflicts, 422 validation (including naive
timestamps and missing idempotency key), 429 rate limited
(`Retry-After: 60`), 500 generic `internal_error` without internals.

Idempotency rules: same key + same payload → original payment, HTTP
200, no new row. Same key + different payload → 409
`idempotency_conflict`. New key + known `end_to_end_id` → 409
`end_to_end_id_conflict`. Payload comparison uses a SHA-256 fingerprint
of the canonical payload (timestamps normalized to UTC first, so the
same instant in another offset is the same payload).

Pagination: `limit` default 20, max 100; `offset` default 0; ordering
is deterministic by ascending `id`. Response:
`{"items": [...], "total": N, "limit": L, "offset": O}`.

### Examples

Create an expected charge:

```bash
curl -X POST localhost:8000/charges \
  -H 'Content-Type: application/json' \
  -H 'X-API-Key: demo-local-api-key' -d '{
  "external_id": "charge-001",
  "payer_reference": "cliente-ficticio-001",
  "amount_cents": 15000,
  "due_date": "2026-12-10"
}'
# 201 {"id":1,"external_id":"charge-001","payer_reference":"cliente-ficticio-001",
#      "amount_cents":15000,"due_date":"2026-12-10","description":null,
#      "status":"pending","created_at":"2026-12-06T12:00:00Z"}
```

Ingest a received Pix payment (simulated):

```bash
curl -X POST localhost:8000/payments \
  -H 'Content-Type: application/json' \
  -H 'X-API-Key: demo-local-api-key' \
  -H 'Idempotency-Key: my-unique-key-001' -d '{
  "end_to_end_id": "E00000000202612060001",
  "charge_external_id": "charge-001",
  "payer_reference": "cliente-ficticio-001",
  "amount_cents": 15000,
  "paid_at": "2026-12-06T09:00:00-03:00"
}'
# 201 {"id":1,...,"paid_at":"2026-12-06T12:00:00Z","status":"matched",
#      "divergence_cents":0,"status_reason":null,"charge_id":1,...}
# Replaying the exact same request returns the same payment with HTTP 200.
```

Error example:

```bash
curl localhost:8000/charges/nope -H 'X-API-Key: demo-local-api-key'
# 404 {"error":{"code":"charge_not_found","message":"charge 'nope' not found"}}
```

Report, metrics, reconciliation run:

```bash
curl localhost:8000/reconciliation/report -H 'X-API-Key: demo-local-api-key'
curl localhost:8000/metrics -H 'X-API-Key: demo-local-api-key'
curl -X POST localhost:8000/reconciliation/run -H 'X-API-Key: demo-local-api-key'
```

### Report indicators (exact definitions)

- `expected_cents`: sum of all non-cancelled charges.
- `matched_cents` / `unmatched_cents` / `pending_cents`: absolute sums
  of matched payments / unmatched payments / pending charges.
- `divergent_cents`: backwards-compatible alias of
  `divergent_payment_volume_cents` — the absolute total amount of
  payments in divergent status.
- `divergent_difference_cents`: signed sum of `paid - expected` over
  divergent payments (can be negative).
- `divergent_difference_abs_cents`: absolute sum of those differences.
- `reconciliation_rate`: paid charges / non-cancelled charges, 0–1.

## Observability

Structured JSON logs (one line per request and per reconciliation
event) with correlation ID, method/path/status/duration and entity
ids/statuses — never payer references, amounts or payloads.
`GET /metrics` returns exact counts by status derived from the
database (matched/divergent/duplicate/unmatched payments and charge
statuses), so it is consistent across restarts and workers.

## Security notes

API-key auth is portfolio-grade, not bank security: role-scoped keys
from the environment only, compared in constant time, never logged.
Store them in a secret manager / deployment env, rotate by setting the
new key and keeping the old one as `*_PREVIOUS` until clients migrate,
then remove the previous. The in-memory per-IP rate limiter
(`RATE_LIMIT_PER_MINUTE`, default 600) returns structured 429s; its
client table is capped (`RATE_LIMIT_MAX_CLIENTS`, default 10000, LRU
eviction, expired entries purged) and the limit is per instance, not
shared between processes. Next steps for a real deployment: per-client
credentials/OAuth, gateway or Redis-backed rate limiting, webhook
signature verification and PSP credential management — none of that is
faked here, and this must not be confused with a real bank integration.

## Tests and CI

```bash
pip install -r requirements-dev.txt
python -m pytest -q                 # SQLite suite; PG tests skip
ruff check app tests scripts migrations
ruff format --check app tests scripts migrations
```

PostgreSQL integration tests (real concurrent settlement/idempotency,
constraints) run when `TEST_DATABASE_URL` points at a disposable
PostgreSQL database; GitHub Actions provides one as a service and also
checks migrations on both engines and builds the Docker image. Those
PostgreSQL/Docker paths are verified in CI, not in every local
environment.

Coverage includes matching/divergence/duplicate rules, payer mismatch,
fallback ambiguity, idempotency replay/conflicts and concurrent races,
settlement guard, DB constraints, transaction rollback, timezone
validation, error formats, auth, rate limiting, pagination/filtering,
metrics/correlation IDs, migrations and report indicators.

## Limitations (known, deliberate)

- No real Pix/BCB/PSP integration: ingestion is simulated via this API.
- No refund workflow for duplicate/divergent payments; they are
  recorded and reported for human review.
- Charge cancellation status exists in the model but has no endpoint.
- Single-currency (BRL cents) and single-tenant by design.

# Pix Reconciliation API

API de reconciliação de pagamentos Pix: cadastro de cobranças esperadas,
ingestão idempotente de pagamentos recebidos, matching automático
(exato, divergente, sem match, duplicado) e relatório de reconciliação.

> English summary: a mid-level Python + database portfolio project.
> FastAPI + SQLAlchemy, PostgreSQL via Docker Compose, SQLite fallback
> for tests/local runs. Payment ingestion is **simulated through the API**
> — there is no real Pix/BCB/PSP integration, and no real money moves.

## Architecture

```
client ──HTTP──> FastAPI (app/api.py)
                   │  validation (app/schemas.py)
                   │  structured errors (app/errors.py)
                   ▼
                 services (app/services.py)  ← reconciliation rules
                   ▼
                 SQLAlchemy (app/models.py)
                   ├── PostgreSQL (Docker Compose)
                   └── SQLite (default, tests / local without Docker)
```

Design decisions worth noticing:

- **Money is integer cents** (`amount_cents`) everywhere. Never float.
- **Idempotency-Key is required** on payment ingestion. Same key + same
  payload replays the original payment (HTTP 200, no new row); same key +
  different payload is a 409. The Pix `end_to_end_id` is also unique, so a
  payment cannot be ingested twice under a fresh key either. Concurrent
  duplicates are handled too: the unique constraints arbitrate the race,
  and the losing request rolls back, re-reads the winner's row and
  resolves as a replay or 409 instead of failing with a 500.
- **Matching is deterministic and explainable** (see `app/services.py`):
  exact amount settles the charge; a different amount marks both payment
  and charge as divergent with the signed difference; paying an already
  paid charge is recorded as duplicate, never silently applied twice;
  unknown references stay unmatched until a reconciliation run can match
  them unambiguously — ambiguity is left for human review, not guessed.
- **Structured errors**: every error is
  `{"error": {"code": "...", "message": "...", "details": [...]}}`.
- **Schema creation** is documented and idempotent via SQLAlchemy metadata
  (`init_db()`), instead of Alembic migrations. That is a deliberate scope
  choice for this project; a production evolution would add Alembic before
  the first schema change on a live database.

## Run with Docker Compose (PostgreSQL)

```bash
docker compose up --build
# API on http://localhost:8000  (docs at /docs)
```

The Compose password is a demo-only local credential.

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

## API examples

Create an expected charge:

```bash
curl -X POST localhost:8000/charges -H 'Content-Type: application/json' -d '{
  "external_id": "charge-001",
  "payer_reference": "cliente-ficticio-001",
  "amount_cents": 15000,
  "due_date": "2026-12-10"
}'
```

Ingest a received Pix payment (simulated) — note the idempotency key:

```bash
curl -X POST localhost:8000/payments \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: my-unique-key-001' -d '{
  "end_to_end_id": "E00000000202612060001",
  "charge_external_id": "charge-001",
  "payer_reference": "cliente-ficticio-001",
  "amount_cents": 15000,
  "paid_at": "2026-12-06T12:00:00Z"
}'
# -> status "matched", charge becomes "paid".
# Replaying the exact same request returns the same payment with HTTP 200.
```

Reconciliation report and re-run:

```bash
curl localhost:8000/reconciliation/report
curl -X POST localhost:8000/reconciliation/run
curl 'localhost:8000/charges?status=pending&limit=20&offset=0'
curl 'localhost:8000/payments?status=unmatched'
```

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
ruff check app tests scripts && ruff format --check app tests scripts
```

Tests run against in-memory SQLite and cover matching rules, divergence,
duplicates, idempotency (replay + conflicts), validation errors,
pagination/filtering, the reconciliation run (including ambiguous matches)
and report totals.

## Limitations (known, deliberate)

- No real Pix/BCB/PSP integration: ingestion is simulated via this API.
  A real integration would add webhook signature verification, PSP
  credentials management and settlement files — none of that is faked here.
- No authentication/authorization: this is a local portfolio project.
- No refund workflow for duplicate/divergent payments; they are recorded
  and reported for human review.
- No Alembic migrations yet (see schema-creation decision above).
- Single-currency (BRL cents) and single-tenant by design.

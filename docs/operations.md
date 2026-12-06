# Operations runbook

## Health vs readiness

- `GET /health` — liveness only: the process is up. Use for container
  liveness probes; it does not touch the database.
- `GET /ready` — readiness: runs `SELECT 1` against the database.
  200 `{"status": "ready"}` or 503 `not_ready`. Use for load-balancer /
  orchestrator readiness so traffic only arrives when the DB answers.
Both are public (no API key) and exempt from rate limiting.

## Production configuration

Set `ENVIRONMENT=production`. Startup then fails fast unless:

- `DATABASE_URL` is explicit PostgreSQL (no SQLite fallback) without a
  default/demo password;
- `API_KEY_ADMIN` (or legacy `API_KEY`) and `API_KEY_INGEST` are set,
  different from each other, at least 16 chars, not demo/default values;
- `RATE_LIMIT_PER_MINUTE` > 0.

Local/test keep the zero-config quickstart (SQLite, auth optional).
Compose is a local demo: it sets demo credentials and must not be
exposed as-is. Store real keys in a secret manager / deployment env,
rotate with the `*_PREVIOUS` variables (see README security notes),
and terminate TLS at the gateway.

## Migrations

PostgreSQL startup runs Alembic to head automatically. Manually:

```bash
DATABASE_URL=postgresql+psycopg://... alembic upgrade head
DATABASE_URL=postgresql+psycopg://... alembic check        # no drift
DATABASE_URL=postgresql+psycopg://... alembic downgrade -1 # one step back
DATABASE_URL=postgresql+psycopg://... alembic downgrade base
```

Downgrades drop the audit immutability triggers (0003), the audit
table (0002) and the initial schema (0001,
including PostgreSQL ENUM types). Back up before downgrading in any
environment with data you care about.

## Backup and restore (PostgreSQL)

```bash
# Backup (custom format, compressed)
pg_dump -Fc "$DATABASE_URL" -f pix-$(date +%F).dump
# Restore into a fresh database
createdb pix_reconciliation_restore
pg_restore -d pix_reconciliation_restore pix-YYYY-MM-DD.dump
# Point DATABASE_URL at the restored DB, run migrations to head, /ready
```

With Compose: `docker compose exec db pg_dump -U pix -Fc pix_reconciliation > backup.dump`
and restore with `pg_restore` inside the db service. Verify restores
periodically; an untested backup is a hope, not a backup. The audit
trail is part of the database and is backed up with it.

## Investigating unmatched payments

1. `GET /reconciliation/pending` — operator queue (unmatched +
   divergent; `status_reason="ambiguous_match"` needs a human choice).
2. `GET /payments?status=unmatched` and `GET /charges/{external_id}`
   to see whether the referenced charge exists and its state.
3. `GET /audit-events?entity_type=payment&entity_id=<id>` (admin) for
   the full history: received, charge located, divergence, manual
   interventions, with correlation ids to find the request logs.
4. Decide: create the missing charge and `POST /reconciliation/run`,
   or resolve manually via
   `POST /payments/{id}/manual-resolution`
   (`assign` / `accept_divergence` / `reject`, justification required).
5. A payment referencing a paid charge is `duplicate` (refund workflow
   is out of scope); referencing a cancelled charge is `divergent`
   with `charge_cancelled`. Neither is ever auto-redirected.

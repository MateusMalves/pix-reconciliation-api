"""Local load/performance probe (not part of the fast test suite).

Runs the real FastAPI app in-process (TestClient) against a temporary
SQLite file: concurrent payment ingestion against pre-created charges,
then a reconciliation run over thousands of unmatched payments.
Reports throughput, P50/P95/P99 latency, reconciliation time and
memory. Numbers are environment-specific; see docs/performance.md.

Usage:
    python scripts/load_test.py --payments 2000 --concurrency 8
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import resource
import sys
import tempfile
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "0")
for _key in list(os.environ):
    if _key.startswith("API_KEY"):
        del os.environ[_key]

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.database import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Charge, Payment, PaymentStatus  # noqa: E402


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _rss_mb() -> float:
    # ru_maxrss is KiB on Linux.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payments", type=int, default=2000)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--reconciliation-payments", type=int, default=2000)
    args = parser.parse_args()

    tmp = tempfile.mkdtemp(prefix="pix-load-")
    logging.getLogger("pix_reconciliation").disabled = True
    engine = create_engine(
        f"sqlite:///{tmp}/load.db",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_get_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    tracemalloc.start()
    rss_before = _rss_mb()
    try:
        with factory() as db:
            db.add_all(
                Charge(
                    external_id=f"load-charge-{i:06d}",
                    payer_reference=f"payer-{i % 100:03d}",
                    amount_cents=10000,
                    due_date=date(2026, 12, 10),
                )
                for i in range(args.payments)
            )
            db.commit()

        with TestClient(app) as client:

            def ingest(i: int) -> float:
                started = time.perf_counter()
                response = client.post(
                    "/payments",
                    json={
                        "end_to_end_id": f"ELOAD{i:020d}",
                        "charge_external_id": f"load-charge-{i:06d}",
                        "payer_reference": f"payer-{i % 100:03d}",
                        "amount_cents": 10000,
                        "paid_at": "2026-12-06T12:00:00Z",
                    },
                    headers={"Idempotency-Key": f"load-key-{i}"},
                )
                assert response.status_code == 201, response.text
                return (time.perf_counter() - started) * 1000

            started = time.perf_counter()
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                latencies = list(pool.map(ingest, range(args.payments)))
            ingestion_seconds = time.perf_counter() - started

            with factory() as db:
                db.add_all(
                    Charge(
                        external_id=f"recon-charge-{i:06d}",
                        payer_reference=f"recon-payer-{i:06d}",
                        amount_cents=5000,
                        due_date=date(2026, 12, 10),
                    )
                    for i in range(args.reconciliation_payments)
                )
                db.add_all(
                    Payment(
                        end_to_end_id=f"ERECON{i:019d}",
                        charge_external_id=f"recon-charge-{i:06d}",
                        payer_reference=f"recon-payer-{i:06d}",
                        amount_cents=5000,
                        paid_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
                        status=PaymentStatus.UNMATCHED,
                        idempotency_key=f"recon-key-{i}",
                        request_fingerprint="0" * 64,
                    )
                    for i in range(args.reconciliation_payments)
                )
                db.commit()

            started = time.perf_counter()
            response = client.post("/reconciliation/run")
            reconciliation_seconds = time.perf_counter() - started
            assert response.status_code == 200, response.text
            recon_result = response.json()
    finally:
        app.dependency_overrides.clear()
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    report = {
        "payments_ingested": args.payments,
        "concurrency": args.concurrency,
        "ingestion_seconds": round(ingestion_seconds, 3),
        "ingestion_rps": round(args.payments / ingestion_seconds, 1),
        "latency_ms": {
            "p50": round(percentile(latencies, 50), 2),
            "p95": round(percentile(latencies, 95), 2),
            "p99": round(percentile(latencies, 99), 2),
        },
        "reconciliation_payments": args.reconciliation_payments,
        "reconciliation_seconds": round(reconciliation_seconds, 3),
        "reconciliation_result": recon_result,
        "memory_rss_mb_before": round(rss_before, 1),
        "memory_rss_mb_peak": round(_rss_mb(), 1),
        "tracemalloc_peak_mb": round(peak_bytes / 1024 / 1024, 1),
        "database": "SQLite file (temporary), in-process TestClient",
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

# Load / performance probe

`scripts/load_test.py` runs the real FastAPI app in-process
(TestClient) against a temporary SQLite file (WAL + busy_timeout):
concurrent ingestion of matched payments, then one reconciliation run
over unmatched payments. It is a probe, not a benchmark suite, and is
kept out of the fast test suite.

```bash
python scripts/load_test.py --payments 2000 --concurrency 8 \
    --reconciliation-payments 2000
```

## Measured run (2026-12-06)

Environment: shared cloud VM, 4 vCPUs visible (AMD EPYC 9D25 host),
~8 GB RAM, Python 3.12.3, Linux 7.0. SQLite file database, in-process
TestClient (no network, no PostgreSQL). Audit trail enabled (several
audit rows per payment). These numbers describe this setup only —
SQLite serializes writers, so ingestion latency under concurrency is
dominated by write-lock contention; PostgreSQL numbers would differ
and are not claimed here.

| Metric | Value |
| --- | --- |
| Payments ingested | 2,000 |
| Concurrency | 8 threads |
| Ingestion time | 50.7 s |
| Ingestion throughput | 39.5 req/s |
| Latency P50 / P95 / P99 | 52 ms / 996 ms / 2,587 ms |
| Reconciliation payments | 2,000 unmatched -> 2,000 matched |
| Reconciliation run time | 7.3 s |
| RSS before / peak | 64 MB / 157 MB |
| tracemalloc peak | 28 MB |

No targets are set: the point is a reproducible measurement and the
honest bottleneck (SQLite single-writer + per-payment audit writes),
not an arbitrary pass/fail bar.

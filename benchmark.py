#!/usr/bin/env python3
"""
Benchmark suite: Aurora DSQL vs Aurora Serverless v2.

Demonstrates the crossover point where DSQL's horizontal scaling
outperforms Serverless v2's vertical scaling.

CloudShell-friendly: saves results incrementally, caps concurrency,
reuses connections via a pool, and flushes output for nohup.

Usage:
    python benchmark.py --target both --duration 30
    python benchmark.py --target dsql --test hot-key --duration 30
    python benchmark.py --target both --duration 20 --concurrency 1 10 50 100
"""

import argparse
import json
import os
import random
import string
import sys
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from typing import Callable

import psycopg2

from db_config import get_dsql_connection, get_aurora_connection


def log(msg: str):
    """Flush-safe print for nohup / background runs."""
    print(msg, flush=True)


@dataclass
class TestResult:
    target: str
    test_name: str
    concurrency: int
    duration_sec: float
    total_txns: int
    successful_txns: int
    failed_txns: int
    tps: float
    avg_latency_ms: float
    p50_latency_ms: float
    p95_latency_ms: float
    p99_latency_ms: float
    conflict_rate_pct: float
    error_breakdown: dict = field(default_factory=dict)


def percentile(sorted_data: list, pct: float) -> float:
    if not sorted_data:
        return 0.0
    k = (len(sorted_data) - 1) * (pct / 100.0)
    f = int(k)
    c = f + 1
    if c >= len(sorted_data):
        return sorted_data[f]
    return sorted_data[f] + (k - f) * (sorted_data[c] - sorted_data[f])


# ---------------------------------------------------------------------------
# Connection pool — reuse connections across concurrency levels
# ---------------------------------------------------------------------------

class ConnectionPool:
    """Thread-safe connection pool. Workers borrow and return connections per-txn."""

    def __init__(self, factory: Callable, size: int):
        self._factory = factory
        self._sem = threading.Semaphore(size)
        self._pool: list = []
        self._lock = threading.Lock()
        self._size = size
        self._created = 0

    def warm(self):
        """Pre-create connections (called from main thread with progress)."""
        log(f"    Warming pool with {self._size} connections...")
        for i in range(self._size):
            try:
                conn = self._factory()
                self._pool.append(conn)
                self._created += 1
            except Exception as e:
                log(f"    Warning: connection {i} failed: {e}")
        log(f"    Pool ready: {self._created}/{self._size} connections")

    def get(self):
        self._sem.acquire()
        with self._lock:
            if self._pool:
                return self._pool.pop()
        # Pool exhausted — create a new one (shouldn't happen after warm)
        try:
            return self._factory()
        except Exception:
            self._sem.release()
            raise

    def put(self, conn):
        try:
            conn.rollback()  # reset any pending txn state
            with self._lock:
                self._pool.append(conn)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
        finally:
            self._sem.release()

    def close_all(self):
        with self._lock:
            for conn in self._pool:
                try:
                    conn.close()
                except Exception:
                    pass
            self._pool.clear()


# ---------------------------------------------------------------------------
# Transaction workloads
# ---------------------------------------------------------------------------

def txn_hot_key_update(conn) -> bool:
    """Anti-pattern: every txn updates the same row. Causes OCC conflicts on DSQL."""
    cur = conn.cursor()
    try:
        cur.execute("BEGIN;")
        cur.execute(
            "UPDATE bench_hot_counter SET counter_value = counter_value + 1, "
            "last_updated = CURRENT_TIMESTAMP WHERE id = 1;"
        )
        cur.execute("SELECT counter_value FROM bench_hot_counter WHERE id = 1;")
        cur.fetchone()
        cur.execute("COMMIT;")
        return True
    except psycopg2.Error:
        conn.rollback()
        raise
    finally:
        cur.close()


def txn_distributed_insert(conn) -> bool:
    """DSQL sweet spot: UUID-keyed inserts with no shared state."""
    cur = conn.cursor()
    event_type = random.choice(["click", "view", "purchase", "signup", "logout"])
    payload = json.dumps({
        "session": str(uuid.uuid4()),
        "value": random.randint(1, 10000),
        "tag": "".join(random.choices(string.ascii_lowercase, k=8)),
    })
    source = random.choice(["web", "mobile", "api", "batch"])
    try:
        cur.execute("BEGIN;")
        cur.execute(
            "INSERT INTO bench_events (event_type, payload, source) "
            "VALUES (%s, %s, %s);",
            (event_type, payload, source),
        )
        cur.execute("COMMIT;")
        return True
    except psycopg2.Error:
        conn.rollback()
        raise
    finally:
        cur.close()


def txn_mixed_oltp(conn) -> bool:
    """Realistic mixed workload: 80% reads, 15% inserts, 5% updates."""
    cur = conn.cursor()
    roll = random.random()
    try:
        cur.execute("BEGIN;")
        if roll < 0.80:
            category = random.choice(["electronics", "clothing", "food", "books", "other"])
            cur.execute(
                "SELECT product_id, name, price, stock FROM bench_products "
                "WHERE category = %s LIMIT 10;",
                (category,),
            )
            cur.fetchall()
        elif roll < 0.95:
            # Pick a random product by offset (avoids ORDER BY random() full scan)
            offset = random.randint(0, 99)
            cur.execute(
                "SELECT product_id, price FROM bench_products "
                "LIMIT 1 OFFSET %s;",
                (offset,),
            )
            row = cur.fetchone()
            if row:
                product_id, price = row
                qty = random.randint(1, 5)
                cur.execute(
                    "INSERT INTO bench_orders "
                    "(product_id, customer_id, quantity, total, status) "
                    "VALUES (%s, %s, %s, %s, 'pending');",
                    (product_id, uuid.uuid4(), qty, float(price) * qty),
                )
        else:
            offset = random.randint(0, 99)
            cur.execute(
                "SELECT product_id FROM bench_products LIMIT 1 OFFSET %s;",
                (offset,),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    "UPDATE bench_products SET stock = stock - 1 "
                    "WHERE product_id = %s AND stock > 0;",
                    (row[0],),
                )
        cur.execute("COMMIT;")
        return True
    except psycopg2.Error:
        conn.rollback()
        raise
    finally:
        cur.close()


# ---------------------------------------------------------------------------
# Benchmark runner
# ---------------------------------------------------------------------------

WORKLOADS = {
    "hot-key": txn_hot_key_update,
    "distributed-insert": txn_distributed_insert,
    "mixed-oltp": txn_mixed_oltp,
}


def run_worker(
    pool: ConnectionPool,
    workload_fn: Callable,
    duration_sec: float,
    results_lock: threading.Lock,
    shared_results: dict,
    max_retries: int = 3,
):
    """Single worker thread: borrows a connection per-txn from the pool."""
    latencies = []
    success = 0
    failures = 0
    conflicts = 0
    errors = defaultdict(int)

    deadline = time.monotonic() + duration_sec

    while time.monotonic() < deadline:
        retries = 0
        while retries <= max_retries and time.monotonic() < deadline:
            try:
                conn = pool.get()
            except Exception:
                failures += 1
                errors["POOL_GET_FAILED"] += 1
                break

            t0 = time.monotonic()
            try:
                workload_fn(conn)
                elapsed_ms = (time.monotonic() - t0) * 1000
                latencies.append(elapsed_ms)
                success += 1
                pool.put(conn)
                break
            except psycopg2.OperationalError:
                # Connection died — close and retry with a fresh one
                try:
                    conn.close()
                except Exception:
                    pass
                retries += 1
                continue
            except psycopg2.Error as e:
                err_code = e.pgcode or "UNKNOWN"
                err_msg = str(e).lower()
                # DSQL OCC conflicts: pgcode OC000/OC001 or standard 40001,
                # or message contains "conflict" / "serialization"
                is_conflict = (
                    err_code in ("OC000", "OC001", "40001")
                    or "occ" in err_msg
                    or "conflict" in err_msg
                    or "serialization" in err_msg
                )
                pool.put(conn)
                if is_conflict:
                    conflicts += 1
                    retries += 1
                    backoff = min(0.1 * (2 ** retries) + random.uniform(0, 0.05), 2.0)
                    time.sleep(backoff)
                    continue
                else:
                    errors[err_code] += 1
                    failures += 1
                    break
            except Exception as e:
                pool.put(conn)
                failures += 1
                errors[type(e).__name__] += 1
                break
        else:
            failures += 1
            errors["MAX_RETRIES_EXCEEDED"] += 1

    with results_lock:
        shared_results["latencies"].extend(latencies)
        shared_results["success"] += success
        shared_results["failures"] += failures
        shared_results["conflicts"] += conflicts
        for k, v in errors.items():
            shared_results["errors"][k] += v


def run_benchmark(
    target_name: str,
    pool: ConnectionPool,
    test_name: str,
    concurrency: int,
    duration_sec: float,
) -> TestResult:
    """Run a single benchmark: N concurrent workers for a fixed duration."""
    log(f"  [{target_name}] {test_name} | concurrency={concurrency} | duration={duration_sec}s")

    shared_results = {
        "latencies": [],
        "success": 0,
        "failures": 0,
        "conflicts": 0,
        "errors": defaultdict(int),
        "connection_errors": 0,
    }
    lock = threading.Lock()

    threads = []
    for i in range(concurrency):
        t = threading.Thread(
            target=run_worker,
            args=(pool, WORKLOADS[test_name], duration_sec, lock, shared_results),
        )
        threads.append(t)

    t_start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    actual_duration = time.monotonic() - t_start

    lats = sorted(shared_results["latencies"])
    total = shared_results["success"] + shared_results["failures"]
    conflict_rate = (
        (shared_results["conflicts"] / total * 100) if total > 0 else 0.0
    )

    result = TestResult(
        target=target_name,
        test_name=test_name,
        concurrency=concurrency,
        duration_sec=round(actual_duration, 2),
        total_txns=total,
        successful_txns=shared_results["success"],
        failed_txns=shared_results["failures"],
        tps=round(shared_results["success"] / actual_duration, 2) if actual_duration > 0 else 0,
        avg_latency_ms=round(sum(lats) / len(lats), 2) if lats else 0,
        p50_latency_ms=round(percentile(lats, 50), 2),
        p95_latency_ms=round(percentile(lats, 95), 2),
        p99_latency_ms=round(percentile(lats, 99), 2),
        conflict_rate_pct=round(conflict_rate, 2),
        error_breakdown=dict(shared_results["errors"]),
    )

    log(
        f"    -> TPS: {result.tps} | p50: {result.p50_latency_ms}ms | "
        f"p99: {result.p99_latency_ms}ms | conflicts: {result.conflict_rate_pct}%"
    )
    return result


# ---------------------------------------------------------------------------
# Incremental result saving
# ---------------------------------------------------------------------------

def save_results(results: list, path: str):
    """Save results to JSON — called after every single test run."""
    with open(path, "w") as f:
        json.dump(results, f, indent=2)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

CONCURRENCY_LEVELS = [1, 10, 50, 100, 200, 500]


def main():
    parser = argparse.ArgumentParser(description="DSQL vs Aurora Serverless v2 benchmark")
    parser.add_argument("--target", choices=["dsql", "aurora", "both"], default="both")
    parser.add_argument("--test", choices=list(WORKLOADS.keys()) + ["all"], default="all")
    parser.add_argument("--duration", type=int, default=30, help="Seconds per test run")
    parser.add_argument("--concurrency", type=int, nargs="*", default=None,
                        help="Override concurrency levels (e.g. --concurrency 1 10 100)")
    parser.add_argument("--max-connections", type=int, default=50,
                        help="Max connections in the pool (default 50). Workers share via semaphore.")
    parser.add_argument("--output", type=str, default="results.json")
    parser.add_argument("--resume", action="store_true",
                        help="Resume from existing results.json (skip completed runs)")
    args = parser.parse_args()

    concurrency_levels = args.concurrency or CONCURRENCY_LEVELS
    tests = list(WORKLOADS.keys()) if args.test == "all" else [args.test]

    targets = []
    if args.target in ("dsql", "both"):
        targets.append(("DSQL", get_dsql_connection))
    if args.target in ("aurora", "both"):
        targets.append(("Aurora-Serverless-v2", get_aurora_connection))

    # Load existing results for --resume
    all_results = []
    completed = set()
    if args.resume and os.path.exists(args.output):
        with open(args.output) as f:
            all_results = json.load(f)
        for r in all_results:
            completed.add((r["target"], r["test_name"], r["concurrency"]))
        log(f"Resuming: {len(completed)} runs already completed")

    for target_name, conn_factory in targets:
        log(f"\n{'='*60}")
        log(f"  Target: {target_name}")
        log(f"{'='*60}")

        # Create connection pool sized to max concurrency needed
        max_c = min(max(concurrency_levels), args.max_connections)
        pool = ConnectionPool(conn_factory, max_c)
        pool.warm()

        for test_name in tests:
            log(f"\n--- Test: {test_name} ---")
            for c in concurrency_levels:
                if (target_name, test_name, c) in completed:
                    log(f"  [{target_name}] {test_name} | concurrency={c} | SKIPPED (already done)")
                    continue

                result = run_benchmark(target_name, pool, test_name, c, args.duration)
                all_results.append(asdict(result))

                # Save after every run so progress isn't lost
                save_results(all_results, args.output)

        pool.close_all()

    log(f"\nAll results saved to {args.output}")
    log("Run: python report.py  to generate the comparison report")


if __name__ == "__main__":
    main()

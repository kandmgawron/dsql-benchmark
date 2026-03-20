#!/usr/bin/env python3
"""
TPC-B benchmark: replicates Marc Bowes' analysis from marc-bowes.com/dsql-tpcb.html

Runs two variants of the TPC-B workload:
  1. "standard" — full TPC-B: updates account, teller, branch + inserts history
     (shows DSQL hot-key problem on branch/teller rows)
  2. "fixed" — no aggregates: updates account + inserts history only
     (shows DSQL horizontal scaling)

Both variants are run against DSQL and Aurora Serverless v2 at multiple
concurrency levels to produce a comparison dataset.

Usage:
    python tpcb_benchmark.py --target both --duration 60
    python tpcb_benchmark.py --target dsql --variant fixed --duration 60
    python tpcb_benchmark.py --target both --duration 60 --concurrency 1 10 100 1000
    python tpcb_benchmark.py --resume  # pick up where you left off
"""

import argparse
import json
import os
import random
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
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class TpcbResult:
    target: str
    variant: str          # "standard" or "fixed"
    scale: int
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
    conflict_count: int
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
# Connection pool (reused from existing benchmark.py pattern)
# ---------------------------------------------------------------------------

class ConnectionPool:
    def __init__(self, factory: Callable, size: int):
        self._factory = factory
        self._sem = threading.Semaphore(size)
        self._pool: list = []
        self._lock = threading.Lock()
        self._size = size

    def warm(self):
        log(f"    Warming pool ({self._size} connections)...")
        created = 0
        for i in range(self._size):
            try:
                self._pool.append(self._factory())
                created += 1
            except Exception as e:
                log(f"    Warning: conn {i} failed: {e}")
        log(f"    Pool ready: {created}/{self._size}")

    def get(self):
        self._sem.acquire()
        with self._lock:
            if self._pool:
                return self._pool.pop()
        try:
            return self._factory()
        except Exception:
            self._sem.release()
            raise

    def put(self, conn):
        try:
            conn.rollback()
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
            for c in self._pool:
                try:
                    c.close()
                except Exception:
                    pass
            self._pool.clear()


# ---------------------------------------------------------------------------
# TPC-B transaction variants
# ---------------------------------------------------------------------------

def txn_standard_tpcb(conn, scale: int) -> bool:
    """
    Standard TPC-B (sort of) — same as pgbench builtin.
    Updates account, teller, branch + inserts history.
    """
    n_accounts = 100_000 * scale
    n_tellers = 10 * scale
    n_branches = scale

    aid = random.randint(1, n_accounts)
    tid = random.randint(1, n_tellers)
    bid = random.randint(1, n_branches)
    delta = random.randint(-5000, 5000)

    cur = conn.cursor()
    try:
        cur.execute("BEGIN;")
        cur.execute(
            "UPDATE pgbench_accounts SET abalance = abalance + %s WHERE aid = %s;",
            (delta, aid),
        )
        cur.execute("SELECT abalance FROM pgbench_accounts WHERE aid = %s;", (aid,))
        cur.fetchone()
        cur.execute(
            "UPDATE pgbench_tellers SET tbalance = tbalance + %s WHERE tid = %s;",
            (delta, tid),
        )
        cur.execute(
            "UPDATE pgbench_branches SET bbalance = bbalance + %s WHERE bid = %s;",
            (delta, bid),
        )
        cur.execute(
            "INSERT INTO pgbench_history (tid, bid, aid, delta, mtime) "
            "VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP);",
            (tid, bid, aid, delta),
        )
        cur.execute("COMMIT;")
        return True
    except psycopg2.Error:
        conn.rollback()
        raise
    finally:
        cur.close()


def txn_fixed_tpcb(conn, scale: int) -> bool:
    """
    Fixed TPC-B — no aggregate updates (no teller/branch updates).
    Only updates account + inserts history.
    This is the variant that scales well on DSQL.
    """
    n_accounts = 100_000 * scale
    n_tellers = 10 * scale
    n_branches = scale

    aid = random.randint(1, n_accounts)
    tid = random.randint(1, n_tellers)
    bid = random.randint(1, n_branches)
    delta = random.randint(-5000, 5000)

    cur = conn.cursor()
    try:
        cur.execute("BEGIN;")
        cur.execute(
            "UPDATE pgbench_accounts SET abalance = abalance + %s WHERE aid = %s;",
            (delta, aid),
        )
        cur.execute("SELECT abalance FROM pgbench_accounts WHERE aid = %s;", (aid,))
        cur.fetchone()
        cur.execute(
            "INSERT INTO pgbench_history (tid, bid, aid, delta, mtime) "
            "VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP);",
            (tid, bid, aid, delta),
        )
        cur.execute("COMMIT;")
        return True
    except psycopg2.Error:
        conn.rollback()
        raise
    finally:
        cur.close()


def txn_fixed_with_reads(conn, scale: int) -> bool:
    """
    Fixed TPC-B + reads — same as fixed but adds SELECT on tellers and branches.
    Shows that reads don't hurt throughput much.
    """
    n_accounts = 100_000 * scale
    n_tellers = 10 * scale
    n_branches = scale

    aid = random.randint(1, n_accounts)
    tid = random.randint(1, n_tellers)
    bid = random.randint(1, n_branches)
    delta = random.randint(-5000, 5000)

    cur = conn.cursor()
    try:
        cur.execute("BEGIN;")
        cur.execute(
            "UPDATE pgbench_accounts SET abalance = abalance + %s WHERE aid = %s;",
            (delta, aid),
        )
        cur.execute("SELECT abalance FROM pgbench_accounts WHERE aid = %s;", (aid,))
        cur.fetchone()
        # Read-only access to tellers and branches (no update)
        cur.execute("SELECT * FROM pgbench_tellers WHERE tid = %s;", (tid,))
        cur.fetchone()
        cur.execute("SELECT * FROM pgbench_branches WHERE bid = %s;", (bid,))
        cur.fetchone()
        cur.execute(
            "INSERT INTO pgbench_history (tid, bid, aid, delta, mtime) "
            "VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP);",
            (tid, bid, aid, delta),
        )
        cur.execute("COMMIT;")
        return True
    except psycopg2.Error:
        conn.rollback()
        raise
    finally:
        cur.close()


VARIANTS = {
    "standard": txn_standard_tpcb,
    "fixed": txn_fixed_tpcb,
    "fixed-with-reads": txn_fixed_with_reads,
}


# ---------------------------------------------------------------------------
# Worker + runner
# ---------------------------------------------------------------------------

def is_conflict(e: psycopg2.Error) -> bool:
    """Detect DSQL OCC conflicts and standard serialization failures."""
    code = e.pgcode or ""
    msg = str(e).lower()
    return (
        code in ("OC000", "OC001", "40001")
        or "occ" in msg
        or "conflict" in msg
        or "serialization" in msg
    )


def run_worker(
    pool: ConnectionPool,
    workload_fn: Callable,
    scale: int,
    duration_sec: float,
    lock: threading.Lock,
    shared: dict,
):
    latencies = []
    success = 0
    failures = 0
    conflicts = 0
    errors = defaultdict(int)
    deadline = time.monotonic() + duration_sec

    while time.monotonic() < deadline:
        try:
            conn = pool.get()
        except Exception:
            failures += 1
            errors["POOL_GET_FAILED"] += 1
            continue

        t0 = time.monotonic()
        try:
            workload_fn(conn, scale)
            elapsed_ms = (time.monotonic() - t0) * 1000
            latencies.append(elapsed_ms)
            success += 1
            pool.put(conn)
        except psycopg2.OperationalError:
            # Dead connection — close and count as failure
            try:
                conn.close()
            except Exception:
                pass
            failures += 1
            errors["CONNECTION_LOST"] += 1
        except psycopg2.Error as e:
            pool.put(conn)
            if is_conflict(e):
                conflicts += 1
                failures += 1
                errors["OCC_CONFLICT"] += 1
            else:
                code = e.pgcode or "UNKNOWN"
                failures += 1
                errors[code] += 1
        except Exception as e:
            pool.put(conn)
            failures += 1
            errors[type(e).__name__] += 1

    with lock:
        shared["latencies"].extend(latencies)
        shared["success"] += success
        shared["failures"] += failures
        shared["conflicts"] += conflicts
        for k, v in errors.items():
            shared["errors"][k] += v


def run_single_benchmark(
    target_name: str,
    pool: ConnectionPool,
    variant: str,
    scale: int,
    concurrency: int,
    duration_sec: float,
) -> TpcbResult:
    """Run one benchmark configuration."""
    log(f"  [{target_name}] {variant} | scale={scale} | c={concurrency} | {duration_sec}s")

    workload_fn = VARIANTS[variant]
    shared = {
        "latencies": [],
        "success": 0,
        "failures": 0,
        "conflicts": 0,
        "errors": defaultdict(int),
    }
    lock = threading.Lock()

    threads = []
    for _ in range(concurrency):
        t = threading.Thread(
            target=run_worker,
            args=(pool, workload_fn, scale, duration_sec, lock, shared),
        )
        threads.append(t)

    t_start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    actual_duration = time.monotonic() - t_start

    lats = sorted(shared["latencies"])
    total = shared["success"] + shared["failures"]
    conflict_rate = (shared["conflicts"] / total * 100) if total > 0 else 0.0

    result = TpcbResult(
        target=target_name,
        variant=variant,
        scale=scale,
        concurrency=concurrency,
        duration_sec=round(actual_duration, 2),
        total_txns=total,
        successful_txns=shared["success"],
        failed_txns=shared["failures"],
        tps=round(shared["success"] / actual_duration, 2) if actual_duration > 0 else 0,
        avg_latency_ms=round(sum(lats) / len(lats), 2) if lats else 0,
        p50_latency_ms=round(percentile(lats, 50), 2),
        p95_latency_ms=round(percentile(lats, 95), 2),
        p99_latency_ms=round(percentile(lats, 99), 2),
        conflict_count=shared["conflicts"],
        conflict_rate_pct=round(conflict_rate, 2),
        error_breakdown=dict(shared["errors"]),
    )

    log(
        f"    -> TPS: {result.tps} | p50: {result.p50_latency_ms}ms | "
        f"p99: {result.p99_latency_ms}ms | conflicts: {result.conflict_rate_pct}% "
        f"({result.conflict_count}/{total})"
    )
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

DEFAULT_CONCURRENCY = [1, 10, 100]


def main():
    parser = argparse.ArgumentParser(
        description="TPC-B benchmark: DSQL vs Aurora Serverless v2"
    )
    parser.add_argument("--target", choices=["dsql", "aurora", "both"], default="both")
    parser.add_argument("--variant", choices=list(VARIANTS.keys()) + ["all"], default="all",
                        help="TPC-B variant to run")
    parser.add_argument("--scale", type=int, default=1,
                        help="Scale factor (must match tpcb_setup.py --scale)")
    parser.add_argument("--duration", type=int, default=60,
                        help="Seconds per test run")
    parser.add_argument("--concurrency", type=int, nargs="*", default=None,
                        help="Concurrency levels (default: 1 10 100)")
    parser.add_argument("--max-connections", type=int, default=100,
                        help="Max connections in pool")
    parser.add_argument("--output", type=str, default="tpcb_results.json")
    parser.add_argument("--resume", action="store_true",
                        help="Skip already-completed runs in output file")
    args = parser.parse_args()

    concurrency_levels = args.concurrency or DEFAULT_CONCURRENCY
    variants = list(VARIANTS.keys()) if args.variant == "all" else [args.variant]

    targets = []
    if args.target in ("dsql", "both"):
        targets.append(("DSQL", get_dsql_connection))
    if args.target in ("aurora", "both"):
        targets.append(("Aurora-Serverless-v2", get_aurora_connection))

    # Resume support
    all_results = []
    completed = set()
    if args.resume and os.path.exists(args.output):
        with open(args.output) as f:
            all_results = json.load(f)
        for r in all_results:
            completed.add((r["target"], r["variant"], r["scale"], r["concurrency"]))
        log(f"Resuming: {len(completed)} runs already completed")

    for target_name, conn_factory in targets:
        log(f"\n{'='*60}")
        log(f"  Target: {target_name}")
        log(f"{'='*60}")

        pool_size = min(max(concurrency_levels), args.max_connections)
        pool = ConnectionPool(conn_factory, pool_size)
        pool.warm()

        for variant in variants:
            log(f"\n--- Variant: {variant} (scale={args.scale}) ---")
            for c in concurrency_levels:
                key = (target_name, variant, args.scale, c)
                if key in completed:
                    log(f"  [{target_name}] {variant} | c={c} | SKIPPED (done)")
                    continue

                result = run_single_benchmark(
                    target_name, pool, variant, args.scale, c, args.duration
                )
                all_results.append(asdict(result))

                # Save after every run
                with open(args.output, "w") as f:
                    json.dump(all_results, f, indent=2)

        pool.close_all()

    log(f"\nAll results saved to {args.output}")
    log("Run: python tpcb_report.py  to generate the comparison report")


if __name__ == "__main__":
    main()

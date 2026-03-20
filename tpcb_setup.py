#!/usr/bin/env python3
"""
TPC-B schema setup for Aurora DSQL and Aurora Serverless v2.

Replicates the pgbench schema from Marc Bowes' blog post:
  - pgbench_branches: 1 row per scale factor
  - pgbench_tellers:  10 rows per scale factor
  - pgbench_accounts: 100,000 rows per scale factor
  - pgbench_history:  starts empty (audit log)

DSQL differences:
  - PKs must be in CREATE TABLE (not added after)
  - No fillfactor
  - No TRUNCATE
  - pgbench_history gets a UUID PK (DSQL requires explicit PKs)

Usage:
    python tpcb_setup.py --target both --scale 1
    python tpcb_setup.py --target dsql --scale 100
"""

import argparse
import sys
import time

from db_config import get_dsql_connection, get_aurora_connection


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Schema DDL
# ---------------------------------------------------------------------------

DSQL_DDL = """
DROP TABLE IF EXISTS pgbench_history;
DROP TABLE IF EXISTS pgbench_accounts;
DROP TABLE IF EXISTS pgbench_tellers;
DROP TABLE IF EXISTS pgbench_branches;

CREATE TABLE pgbench_branches (
    bid INT PRIMARY KEY,
    bbalance INT,
    filler CHAR(88)
);

CREATE TABLE pgbench_tellers (
    tid INT PRIMARY KEY,
    bid INT,
    tbalance INT,
    filler CHAR(84)
);

CREATE TABLE pgbench_accounts (
    aid INT PRIMARY KEY,
    bid INT,
    abalance INT,
    filler CHAR(84)
);

CREATE TABLE pgbench_history (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tid INT,
    bid INT,
    aid INT,
    delta INT,
    mtime TIMESTAMP,
    filler CHAR(22)
);
"""

AURORA_DDL = """
DROP TABLE IF EXISTS pgbench_history;
DROP TABLE IF EXISTS pgbench_accounts;
DROP TABLE IF EXISTS pgbench_tellers;
DROP TABLE IF EXISTS pgbench_branches;

CREATE TABLE pgbench_branches (
    bid INT PRIMARY KEY,
    bbalance INT,
    filler CHAR(88)
);

CREATE TABLE pgbench_tellers (
    tid INT PRIMARY KEY,
    bid INT,
    tbalance INT,
    filler CHAR(84)
);

CREATE TABLE pgbench_accounts (
    aid INT PRIMARY KEY,
    bid INT,
    abalance INT,
    filler CHAR(84)
);

CREATE TABLE pgbench_history (
    tid INT,
    bid INT,
    aid INT,
    delta INT,
    mtime TIMESTAMP,
    filler CHAR(22)
);
"""


def run_ddl(conn, ddl, label):
    """Execute DDL statements one at a time."""
    conn.autocommit = True
    cur = conn.cursor()
    for stmt in ddl.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            cur.execute(stmt + ";")
    cur.close()
    log(f"  [{label}] Schema created.")


def seed_data(conn, scale, label, batch_size=1000):
    """Insert branches, tellers, and accounts for the given scale factor."""
    conn.autocommit = True
    cur = conn.cursor()

    n_branches = scale
    n_tellers = 10 * scale
    n_accounts = 100_000 * scale

    # Branches
    log(f"  [{label}] Inserting {n_branches} branches...")
    for b in range(1, n_branches + 1):
        cur.execute(
            "INSERT INTO pgbench_branches (bid, bbalance, filler) VALUES (%s, 0, '')",
            (b,),
        )

    # Tellers
    log(f"  [{label}] Inserting {n_tellers} tellers...")
    for t in range(1, n_tellers + 1):
        cur.execute(
            "INSERT INTO pgbench_tellers (tid, bid, tbalance, filler) VALUES (%s, %s, 0, '')",
            (t, (t - 1) // 10 + 1),
        )

    # Accounts — batch insert via generate_series
    log(f"  [{label}] Inserting {n_accounts} accounts (batches of {batch_size})...")
    inserted = 0
    for offset in range(0, n_accounts, batch_size):
        count = min(batch_size, n_accounts - offset)
        start = offset + 1
        end = offset + count
        cur.execute(
            f"INSERT INTO pgbench_accounts (aid, bid, abalance, filler) "
            f"SELECT g, (g - 1) / {100_000} + 1, 0, '' "
            f"FROM generate_series({start}, {end}) AS g"
        )
        inserted += count
        if inserted % 10000 == 0 or inserted == n_accounts:
            log(f"    [{label}] {inserted}/{n_accounts} accounts inserted")

    # Verify
    cur.execute("SELECT count(*) FROM pgbench_branches")
    b_count = cur.fetchone()[0]
    cur.execute("SELECT count(*) FROM pgbench_tellers")
    t_count = cur.fetchone()[0]
    cur.execute("SELECT count(*) FROM pgbench_accounts")
    a_count = cur.fetchone()[0]
    log(f"  [{label}] Seeded: {b_count} branches, {t_count} tellers, {a_count} accounts")
    cur.close()


def setup_target(conn_factory, ddl, scale, label):
    """Full setup: DDL + seed data."""
    log(f"\n{'='*50}")
    log(f"  Setting up {label} (scale={scale})")
    log(f"{'='*50}")

    t0 = time.time()
    conn = conn_factory()
    run_ddl(conn, ddl, label)
    seed_data(conn, scale, label)
    elapsed = time.time() - t0
    log(f"  [{label}] Setup complete in {elapsed:.1f}s")
    conn.close()


def main():
    parser = argparse.ArgumentParser(description="TPC-B schema setup")
    parser.add_argument("--target", choices=["dsql", "aurora", "both"], default="both")
    parser.add_argument("--scale", type=int, default=1,
                        help="Scale factor: 1=100K accounts, 100=10M accounts")
    args = parser.parse_args()

    if args.target in ("dsql", "both"):
        setup_target(get_dsql_connection, DSQL_DDL, args.scale, "DSQL")
    if args.target in ("aurora", "both"):
        setup_target(get_aurora_connection, AURORA_DDL, args.scale, "Aurora")


if __name__ == "__main__":
    main()

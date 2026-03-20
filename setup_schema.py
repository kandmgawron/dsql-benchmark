#!/usr/bin/env python3
"""
Setup test schemas on Aurora DSQL and/or Aurora Serverless v2.

Usage:
    python setup_schema.py --target dsql
    python setup_schema.py --target aurora
    python setup_schema.py --target both
"""

import argparse
import sys
from db_config import get_dsql_connection, get_aurora_connection

# DSQL-compatible schema (no foreign keys, no SERIAL, UUID PKs)
DSQL_SCHEMA = """
DROP TABLE IF EXISTS bench_orders;
DROP TABLE IF EXISTS bench_events;
DROP TABLE IF EXISTS bench_products;
DROP TABLE IF EXISTS bench_hot_counter;

CREATE TABLE bench_hot_counter (
    id INT PRIMARY KEY,
    counter_value BIGINT NOT NULL DEFAULT 0,
    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE bench_products (
    product_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    price NUMERIC(10, 2) NOT NULL,
    stock INT NOT NULL DEFAULT 0,
    category TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE bench_orders (
    order_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    product_id UUID NOT NULL,
    customer_id UUID NOT NULL,
    quantity INT NOT NULL,
    total NUMERIC(10, 2) NOT NULL,
    status TEXT DEFAULT 'pending',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE bench_events (
    event_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_type TEXT NOT NULL,
    payload TEXT,
    source TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO bench_hot_counter (id, counter_value) VALUES (1, 0);
"""

# Aurora Serverless v2 schema (standard PG with SERIAL, foreign keys)
AURORA_SCHEMA = """
DROP TABLE IF EXISTS bench_orders;
DROP TABLE IF EXISTS bench_events;
DROP TABLE IF EXISTS bench_products;
DROP TABLE IF EXISTS bench_hot_counter;

CREATE TABLE bench_hot_counter (
    id INT PRIMARY KEY,
    counter_value BIGINT NOT NULL DEFAULT 0,
    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE bench_products (
    product_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    price NUMERIC(10, 2) NOT NULL,
    stock INT NOT NULL DEFAULT 0,
    category TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE bench_orders (
    order_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    product_id UUID NOT NULL,
    customer_id UUID NOT NULL,
    quantity INT NOT NULL,
    total NUMERIC(10, 2) NOT NULL,
    status TEXT DEFAULT 'pending',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE bench_events (
    event_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_type TEXT NOT NULL,
    payload TEXT,
    source TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO bench_hot_counter (id, counter_value) VALUES (1, 0);
"""

SEED_PRODUCTS = """
INSERT INTO bench_products (name, price, stock, category)
SELECT
    'Product-' || g,
    (random() * 100 + 1)::NUMERIC(10,2),
    (random() * 1000)::INT,
    CASE (g % 5)
        WHEN 0 THEN 'electronics'
        WHEN 1 THEN 'clothing'
        WHEN 2 THEN 'food'
        WHEN 3 THEN 'books'
        ELSE 'other'
    END
FROM generate_series(1, {count}) AS g;
"""


def setup_dsql(seed_count: int = 1000):
    print("[DSQL] Connecting...")
    conn = get_dsql_connection()
    conn.autocommit = True
    cur = conn.cursor()

    print("[DSQL] Creating schema...")
    for stmt in DSQL_SCHEMA.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            cur.execute(stmt + ";")

    print(f"[DSQL] Seeding {seed_count} products (in batches)...")
    batch_size = 500
    for offset in range(0, seed_count, batch_size):
        count = min(batch_size, seed_count - offset)
        cur.execute(SEED_PRODUCTS.format(count=count))

    cur.execute("SELECT count(*) FROM bench_products;")
    print(f"[DSQL] Products seeded: {cur.fetchone()[0]}")
    cur.close()
    conn.close()
    print("[DSQL] Setup complete.\n")


def setup_aurora(seed_count: int = 1000):
    print("[Aurora] Connecting...")
    conn = get_aurora_connection()
    conn.autocommit = True
    cur = conn.cursor()

    print("[Aurora] Creating schema...")
    for stmt in AURORA_SCHEMA.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            cur.execute(stmt + ";")

    print(f"[Aurora] Seeding {seed_count} products...")
    cur.execute(SEED_PRODUCTS.format(count=seed_count))

    cur.execute("SELECT count(*) FROM bench_products;")
    print(f"[Aurora] Products seeded: {cur.fetchone()[0]}")
    cur.close()
    conn.close()
    print("[Aurora] Setup complete.\n")


def main():
    parser = argparse.ArgumentParser(description="Setup benchmark schemas")
    parser.add_argument("--target", choices=["dsql", "aurora", "both"], default="both")
    parser.add_argument("--seed-count", type=int, default=1000)
    args = parser.parse_args()

    if args.target in ("dsql", "both"):
        setup_dsql(args.seed_count)
    if args.target in ("aurora", "both"):
        setup_aurora(args.seed_count)


if __name__ == "__main__":
    main()

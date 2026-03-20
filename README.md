# Aurora DSQL vs Aurora Serverless v2 — Benchmark Suite

Two benchmark suites for comparing Aurora DSQL and Aurora Serverless v2.

## TPC-B Benchmark (Replicating Marc Bowes' Analysis)

Replicates the analysis from [DSQL sucks at TPC-B](https://marc-bowes.com/dsql-tpcb.html)
by Marc Bowes. Runs three TPC-B variants to demonstrate DSQL's hot-key problem
and horizontal scaling characteristics.

### Variants

| Variant | Description | DSQL Behavior |
|---------|-------------|---------------|
| `standard` | Full TPC-B: update account + teller + branch + insert history | Hot key on branch → OCC conflicts at high concurrency |
| `fixed` | No aggregates: update account + insert history only | Scales horizontally — no hot keys |
| `fixed-with-reads` | Fixed + SELECT on tellers/branches (read-only) | Same scaling, slightly higher latency |

### Quick Start

```bash
# Deploy to EC2
./deploy.sh

# SSH into EC2 (preferred over SSM — faster, no timeouts):
ssh -i benchmark-ec2-key.pem ssm-user@3.239.60.116
cd ~/test-package

# 1. Setup schema
python3 tpcb_setup.py --target both --scale 1

# 2. Run benchmark
python3 tpcb_benchmark.py --target both --duration 60 --concurrency 1 10 100 1000

# 3. Generate report
python3 tpcb_report.py
```

### Files

| File | Purpose |
|------|---------|
| `tpcb_setup.py` | Creates pgbench schema + seeds data (handles DSQL incompatibilities) |
| `tpcb_benchmark.py` | Runs TPC-B variants at multiple concurrency levels |
| `tpcb_report.py` | Generates terminal tables, PNG charts, HTML dashboard |
| `deploy.sh` | Packages, uploads to S3, installs on EC2 via SSM |
| `db_config.py` | Shared connection config (DSQL token gen, Aurora SSL) |

### Marc's Reference Numbers (DSQL, scale=1)

| Variant | c | TPS | Failure Rate | Latency |
|---------|---|-----|-------------|---------|
| standard | 1 | ~58 | 0% | ~17ms |
| standard | 100 | ~11 | 98.9% | ~89ms |
| fixed | 100 | 6,563 | 0.001% | ~15ms |
| fixed + reads | 100 | 5,547 | ~0% | ~18ms |
| fixed + reads | 1000 | 11,614 | 0.01% | ~86ms |

### Environment Variables (set on EC2 under ssm-user)

```
DSQL_ENDPOINT=lftt6kj5b5c4fz2s2waf7i32ve.dsql.us-east-1.on.aws
DSQL_REGION=us-east-1
AURORA_HOST=serverless-demo-instance-1.c3sqygacktrc.us-east-1.rds.amazonaws.com
AURORA_USER=postgres
AURORA_PASSWORD=<password>
AURORA_PORT=5432
AURORA_DB=postgres
AURORA_SSLMODE=require
```

---

## Original Benchmark Suite

The original `benchmark.py` / `setup_schema.py` / `report.py` files run
custom workloads (hot-key, distributed-insert, mixed-oltp) designed to
show DSQL's strengths and weaknesses with different access patterns.

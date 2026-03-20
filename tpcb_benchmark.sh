#!/bin/bash
# ============================================================================
# TPC-B Benchmark using pgbench (Marc Bowes' fork with --dsql)
#
# Runs standard and fixed TPC-B variants against DSQL and Aurora Serverless v2.
# Replicates Marc Bowes' analysis: https://marc-bowes.com/dsql-tpcb.html
#
# Prerequisites:
#   - Marc's pgbench fork installed (./install_pgbench_dsql.sh)
#   - Schema initialized on both targets
#   - Environment variables set (DSQL_ENDPOINT, AURORA_HOST, etc.)
#
# Usage:
#   ./tpcb_benchmark.sh                                    # all tests, both targets
#   ./tpcb_benchmark.sh --duration 30                      # shorter runs
#   ./tpcb_benchmark.sh --target dsql                      # DSQL only
#   ./tpcb_benchmark.sh --skip-standard                    # skip standard (hot key) variant
#   ./tpcb_benchmark.sh --standard-concurrency "1 10"      # concurrency for standard variant
#   ./tpcb_benchmark.sh --fixed-concurrency "1 10 100 1000"  # concurrency for fixed variant
# ============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# Auto-detect pgbench binaries
# Marc's fork for DSQL (--dsql flag), system pgbench for Aurora
# ---------------------------------------------------------------------------
PGBENCH_BUILD_DIR="${HOME}/pgbench-dsql-build"
DSQL_PGBENCH=""
AURORA_PGBENCH=""

if [ -x "${PGBENCH_BUILD_DIR}/src/bin/pgbench/pgbench" ]; then
    DSQL_PGBENCH="${PGBENCH_BUILD_DIR}/src/bin/pgbench/pgbench"
    export LD_LIBRARY_PATH="${PGBENCH_BUILD_DIR}/src/interfaces/libpq:${LD_LIBRARY_PATH:-}"
    echo "DSQL pgbench: ${DSQL_PGBENCH} (Marc Bowes' fork)"
else
    echo "ERROR: Marc's pgbench fork not found. Run install_pgbench_dsql.sh first."
    exit 1
fi

if command -v /usr/bin/pgbench &>/dev/null; then
    AURORA_PGBENCH="/usr/bin/pgbench"
    echo "Aurora pgbench: ${AURORA_PGBENCH} (system)"
elif command -v pgbench &>/dev/null; then
    AURORA_PGBENCH="pgbench"
    echo "Aurora pgbench: $(which pgbench)"
else
    echo "WARNING: No system pgbench found for Aurora. Install postgresql-contrib."
    echo "         Aurora benchmarks will use Marc's fork (may segfault without --dsql)."
    AURORA_PGBENCH="${DSQL_PGBENCH}"
fi

${DSQL_PGBENCH} --version
echo ""

# Defaults
DURATION=60
SCALE=1
TARGET="both"
SKIP_STANDARD=false
SKIP_FIXED=false
STANDARD_CONCURRENCY="1 10"
FIXED_CONCURRENCY="1 10 100 1000"
RESULTS_DIR="tpcb_results"

# Parse args
while [[ $# -gt 0 ]]; do
    case $1 in
        --duration) DURATION="$2"; shift 2 ;;
        --scale) SCALE="$2"; shift 2 ;;
        --target) TARGET="$2"; shift 2 ;;
        --skip-standard) SKIP_STANDARD=true; shift ;;
        --skip-fixed) SKIP_FIXED=true; shift ;;
        --standard-concurrency) STANDARD_CONCURRENCY="$2"; shift 2 ;;
        --fixed-concurrency) FIXED_CONCURRENCY="$2"; shift 2 ;;
        --results-dir) RESULTS_DIR="$2"; shift 2 ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
done

mkdir -p "${RESULTS_DIR}"

N_ACCOUNTS=$((100000 * SCALE))
N_TELLERS=$((10 * SCALE))
N_BRANCHES=${SCALE}

# ---------------------------------------------------------------------------
# Create custom pgbench script files for the "fixed" variants
# (Standard TPC-B uses pgbench's builtin — no script file needed)
# ---------------------------------------------------------------------------

# Fixed TPC-B — no aggregate updates (Marc's fix that makes DSQL scale)
cat > /tmp/tpcb-fixed.sql << EOF
\set aid random(1, ${N_ACCOUNTS})
\set bid random(1, ${N_BRANCHES})
\set tid random(1, ${N_TELLERS})
\set delta random(-5000, 5000)
BEGIN;
UPDATE pgbench_accounts SET abalance = abalance + :delta WHERE aid = :aid;
SELECT abalance FROM pgbench_accounts WHERE aid = :aid;
INSERT INTO pgbench_history (tid, bid, aid, delta, mtime) VALUES (:tid, :bid, :aid, :delta, CURRENT_TIMESTAMP);
END;
EOF

echo "=== TPC-B Benchmark (pgbench) ==="
echo "Duration: ${DURATION}s | Scale: ${SCALE}"
echo "Standard concurrency: ${STANDARD_CONCURRENCY}"
echo "Fixed concurrency:    ${FIXED_CONCURRENCY}"
echo ""

# ---------------------------------------------------------------------------
# Helper: generate DSQL auth token (refreshed per run since they expire)
# ---------------------------------------------------------------------------
get_dsql_password() {
    aws dsql generate-db-connect-admin-auth-token \
        --hostname "${DSQL_ENDPOINT}" \
        --region "${DSQL_REGION:-us-east-1}" \
        --expires-in 3600 2>/dev/null
}

# ---------------------------------------------------------------------------
# Helper: run a single pgbench test and save output
# ---------------------------------------------------------------------------
run_test() {
    local LABEL="$1"       # DSQL or Aurora
    local VARIANT="$2"     # standard, fixed, fixed-reads
    local CLIENTS="$3"
    local HOST="$4"
    local PORT="$5"
    local USER="$6"
    local DBNAME="$7"
    local PASSWORD="$8"
    local SSLMODE="$9"
    local USE_DSQL="${10:-false}"
    local PGBENCH_BIN="${11:-pgbench}"

    local OUTFILE="${RESULTS_DIR}/${LABEL}_${VARIANT}_c${CLIENTS}.txt"
    local JOBS=${CLIENTS}
    if [ "${JOBS}" -gt 100 ]; then
        JOBS=100
    fi

    echo "  [${LABEL}] ${VARIANT} | c=${CLIENTS} | ${DURATION}s"

    # Build pgbench command
    local PGBENCH_ARGS="-n -T ${DURATION} -c ${CLIENTS} -j ${JOBS} --verbose-errors"

    # Add --dsql flag for DSQL target
    if [ "${USE_DSQL}" = "true" ]; then
        PGBENCH_ARGS="--dsql ${PGBENCH_ARGS}"
    fi

    # Standard uses builtin TPC-B; fixed variant uses custom script
    case "${VARIANT}" in
        standard)
            # Use pgbench's builtin TPC-B (sort of)
            ;;
        fixed)
            PGBENCH_ARGS="${PGBENCH_ARGS} -f /tmp/tpcb-fixed.sql"
            ;;
    esac

    # Run pgbench (full output to file, summary to terminal)
    PGPASSWORD="${PASSWORD}" \
    PGSSLMODE="${SSLMODE}" \
    ${PGBENCH_BIN} \
        -h "${HOST}" \
        -p "${PORT}" \
        -U "${USER}" \
        -d "${DBNAME}" \
        ${PGBENCH_ARGS} \
        > "${OUTFILE}" 2>&1

    # Extract and display summary lines only
    grep -E '(tps =|latency average|number of transactions|number of failed|initial connection)' "${OUTFILE}" | sed 's/^/    /'
    echo ""
}

# ---------------------------------------------------------------------------
# Initialize DSQL schema using pgbench --dsql -i (if Marc's fork is available)
# ---------------------------------------------------------------------------
init_dsql() {
    echo "--- Initializing DSQL schema with pgbench --dsql -i ---"
    local TOKEN
    TOKEN=$(get_dsql_password)
    PGPASSWORD="${TOKEN}" \
    PGSSLMODE="verify-full" \
    pgbench --dsql \
        -h "${DSQL_ENDPOINT}" \
        -p 5432 \
        -U admin \
        -d postgres \
        -i \
        --scale "${SCALE}" \
        2>&1
    echo "  DSQL schema initialized."
    echo ""
}

init_aurora() {
    echo "--- Initializing Aurora schema with pgbench -i ---"
    PGPASSWORD="${AURORA_PASSWORD}" \
    PGSSLMODE="${AURORA_SSLMODE:-require}" \
    pgbench \
        -h "${AURORA_HOST}" \
        -p "${AURORA_PORT:-5432}" \
        -U "${AURORA_USER}" \
        -d "${AURORA_DB:-postgres}" \
        -i \
        --scale "${SCALE}" \
        2>&1
    echo "  Aurora schema initialized."
    echo ""
}

# ---------------------------------------------------------------------------
# Run benchmarks
# ---------------------------------------------------------------------------

# DSQL
if [ "${TARGET}" = "dsql" ] || [ "${TARGET}" = "both" ]; then
    echo "============================================================"
    echo "  Target: DSQL"
    echo "============================================================"

    # Standard variant (hot-key anti-pattern — low concurrency only)
    if [ "${SKIP_STANDARD}" = false ]; then
        echo ""
        echo "--- Variant: standard (builtin TPC-B — hot key anti-pattern) ---"
        for C in ${STANDARD_CONCURRENCY}; do
            TOKEN=$(get_dsql_password)
            run_test "DSQL" "standard" "${C}" \
                "${DSQL_ENDPOINT}" "5432" "admin" "postgres" \
                "${TOKEN}" "verify-full" "true" "${DSQL_PGBENCH}"
        done
    fi

    # Fixed variant (DSQL-friendly — scales horizontally)
    if [ "${SKIP_FIXED}" = false ]; then
        echo ""
        echo "--- Variant: fixed (no aggregates — DSQL scales here) ---"
        for C in ${FIXED_CONCURRENCY}; do
            TOKEN=$(get_dsql_password)
            run_test "DSQL" "fixed" "${C}" \
                "${DSQL_ENDPOINT}" "5432" "admin" "postgres" \
                "${TOKEN}" "verify-full" "true" "${DSQL_PGBENCH}"
        done
    fi
fi

# Aurora
if [ "${TARGET}" = "aurora" ] || [ "${TARGET}" = "both" ]; then
    echo ""
    echo "============================================================"
    echo "  Target: Aurora Serverless v2"
    echo "============================================================"

    # Standard variant (Aurora handles this well — single-node advantage)
    if [ "${SKIP_STANDARD}" = false ]; then
        echo ""
        echo "--- Variant: standard (builtin TPC-B) ---"
        for C in ${STANDARD_CONCURRENCY}; do
            run_test "Aurora" "standard" "${C}" \
                "${AURORA_HOST}" "${AURORA_PORT:-5432}" \
                "${AURORA_USER}" "${AURORA_DB:-postgres}" \
                "${AURORA_PASSWORD}" "${AURORA_SSLMODE:-require}" "false" "${AURORA_PGBENCH}"
        done
    fi

    # Fixed variant (compare scaling against DSQL)
    if [ "${SKIP_FIXED}" = false ]; then
        echo ""
        echo "--- Variant: fixed (no aggregates) ---"
        for C in ${FIXED_CONCURRENCY}; do
            run_test "Aurora" "fixed" "${C}" \
                "${AURORA_HOST}" "${AURORA_PORT:-5432}" \
                "${AURORA_USER}" "${AURORA_DB:-postgres}" \
                "${AURORA_PASSWORD}" "${AURORA_SSLMODE:-require}" "false" "${AURORA_PGBENCH}"
        done
    fi
fi

echo ""
echo "============================================================"
echo "  All results saved to ${RESULTS_DIR}/"
echo "============================================================"
echo ""
echo "Generate report:  python3 tpcb_report.py --results-dir ${RESULTS_DIR}"

# ---------------------------------------------------------------------------
# Auto-generate report and upload to S3
# ---------------------------------------------------------------------------
S3_BUCKET="test-packages-211125502725-us-east-1-an"
S3_REGION="us-east-1"

echo ""
echo "Generating report..."
python3 tpcb_report.py --results-dir "${RESULTS_DIR}" --chart-dir tpcb_charts --html tpcb_report.html

echo ""
echo "Uploading to S3..."
aws s3 cp tpcb_report.html "s3://${S3_BUCKET}/tpcb_report.html" --content-type "text/html" --region "${S3_REGION}"
aws s3 cp --recursive tpcb_charts/ "s3://${S3_BUCKET}/tpcb_charts/" --region "${S3_REGION}"
aws s3 cp --recursive "${RESULTS_DIR}/" "s3://${S3_BUCKET}/tpcb_results/" --region "${S3_REGION}"

REPORT_URL="https://${S3_BUCKET}.s3.${S3_REGION}.amazonaws.com/tpcb_report.html"
echo ""
echo "============================================================"
echo "  Report: ${REPORT_URL}"
echo "============================================================"

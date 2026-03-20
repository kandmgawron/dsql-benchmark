#!/bin/bash
# ============================================================================
# Install Marc Bowes' pgbench fork with --dsql support
# Source: https://github.com/marcbowes/postgres
#
# This builds pgbench (and psql) from source with DSQL token generation
# built into libpq. Takes ~10-15 min on t3.medium.
#
# Usage:
#   ./install_pgbench_dsql.sh
#
# After install:
#   source ~/.bashrc   # picks up PATH and LD_LIBRARY_PATH
#   pgbench --dsql --host $DSQL_ENDPOINT --user admin --dbname postgres -T 10 -c 1
# ============================================================================

set -euo pipefail

BUILD_DIR="/home/ssm-user/pgbench-dsql-build"
REPO="https://github.com/marcbowes/postgres.git"

echo "=== Installing Marc Bowes' pgbench with --dsql support ==="
echo ""

# Step 1: Install build dependencies
echo "[1/3] Installing build dependencies..."
sudo yum groupinstall -y "Development Tools" 2>/dev/null || true
sudo yum install -y \
    gcc make cmake golang \
    readline-devel \
    zlib-devel \
    openssl-devel \
    libxml2-devel \
    libicu-devel \
    flex bison \
    perl perl-IPC-Cmd \
    2>/dev/null

echo "  Build deps installed."

# Step 2: Clone the repo (with submodules for aws-dsql-auth)
echo "[2/3] Cloning marcbowes/postgres..."
rm -rf "${BUILD_DIR}"
git clone --recursive "${REPO}" "${BUILD_DIR}"
echo "  Cloned."

# Step 3: Build using the repo's own build script
echo "[3/3] Building (this takes ~10-15 min on t3.medium)..."
cd "${BUILD_DIR}"
bash scripts/build-dsql.sh
echo "  Build complete."

# Set up PATH and LD_LIBRARY_PATH for convenience
PGBENCH_BIN="${BUILD_DIR}/src/bin/pgbench"
PSQL_BIN="${BUILD_DIR}/src/bin/psql"
LIBPQ_DIR="${BUILD_DIR}/src/interfaces/libpq"

# Add to bashrc if not already there
if ! grep -q "pgbench-dsql-build" ~/.bashrc 2>/dev/null; then
    cat >> ~/.bashrc << EOF

# pgbench with --dsql support
export PATH="${PGBENCH_BIN}:${PSQL_BIN}:\$PATH"
export LD_LIBRARY_PATH="${LIBPQ_DIR}:\${LD_LIBRARY_PATH:-}"
EOF
fi

export PATH="${PGBENCH_BIN}:${PSQL_BIN}:${PATH}"
export LD_LIBRARY_PATH="${LIBPQ_DIR}:${LD_LIBRARY_PATH:-}"

# Verify
echo ""
echo "=== Verification ==="
pgbench --version
psql --version

echo ""
echo "=== Installation complete ==="
echo ""
echo "Run: source ~/.bashrc"
echo ""
echo "Quick start:"
echo "  pgbench --dsql --host \$DSQL_ENDPOINT --user admin --dbname postgres -T 10 -c 1"

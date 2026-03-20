#!/bin/bash
# ============================================================================
# TPC-B Benchmark Deployment Script
# Uploads test package to S3 and installs on EC2 via SSM
#
# Prerequisites:
#   - AWS CLI configured with profile 'work'
#   - EC2 instance running with SSM agent
#   - Env vars set on EC2 under ssm-user (DSQL_ENDPOINT, AURORA_HOST, etc.)
#
# Usage:
#   ./deploy.sh           # package, upload, install on EC2
# ============================================================================

set -euo pipefail

PROFILE="work"
BUCKET="test-packages-211125502725-us-east-1-an"
INSTANCE="i-090209d712ebbb583"
REGION="us-east-1"
PACKAGE_NAME="test-package.zip"

echo "=== TPC-B Benchmark Deployment ==="

# Step 1: Package
echo "[1/3] Packaging..."
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "${SCRIPT_DIR}"
rm -f "/tmp/${PACKAGE_NAME}"
zip -r "/tmp/${PACKAGE_NAME}" . \
    -x "*.pyc" "*__pycache__/*" "*.json" "charts/*" "tpcb_charts/*" \
       "*.html" "*.png" ".DS_Store" "*node_modules/*"
echo "  Created /tmp/${PACKAGE_NAME}"

# Step 2: Upload to S3
echo "[2/3] Uploading to s3://${BUCKET}/${PACKAGE_NAME}..."
aws s3 cp "/tmp/${PACKAGE_NAME}" "s3://${BUCKET}/${PACKAGE_NAME}" --profile "${PROFILE}"
echo "  Uploaded."

# Step 3: Install on EC2 via SSM
echo "[3/3] Installing on EC2 ${INSTANCE} via SSM..."

# Write SSM parameters to a temp JSON file (avoids shell quoting hell)
SSM_PARAMS=$(mktemp /tmp/ssm-params-XXXXXX.json)
cat > "${SSM_PARAMS}" <<'JSONEOF'
{
  "commands": [
    "sudo -i -u ssm-user bash << 'REMOTE'",
    "set -e",
    "cd /home/ssm-user",
    "rm -rf test-package",
    "mkdir -p test-package",
    "cd test-package",
    "aws s3 cp s3://test-packages-211125502725-us-east-1-an/test-package.zip .",
    "unzip -o test-package.zip",
    "rm test-package.zip",
    "pip3 install -q -r requirements.txt 2>/dev/null || pip install -q -r requirements.txt 2>/dev/null",
    "echo '=== Install complete ==='",
    "ls -la *.py",
    "REMOTE"
  ]
}
JSONEOF

CMD_ID=$(aws ssm send-command \
    --instance-ids "${INSTANCE}" \
    --document-name "AWS-RunShellScript" \
    --parameters "file://${SSM_PARAMS}" \
    --timeout-seconds 120 \
    --region "${REGION}" \
    --profile "${PROFILE}" \
    --output text \
    --query "Command.CommandId")

rm -f "${SSM_PARAMS}"

echo "  Command ID: ${CMD_ID}"
echo ""

# Wait for completion
echo "Waiting for install to complete..."
for i in $(seq 1 30); do
    sleep 2
    STATUS=$(aws ssm get-command-invocation \
        --instance-id "${INSTANCE}" \
        --command-id "${CMD_ID}" \
        --region "${REGION}" \
        --profile "${PROFILE}" \
        --output text \
        --query "Status" 2>/dev/null || echo "Pending")
    if [ "${STATUS}" = "Success" ]; then
        echo "  Install succeeded."
        echo ""
        echo "--- Output ---"
        aws ssm get-command-invocation \
            --instance-id "${INSTANCE}" \
            --command-id "${CMD_ID}" \
            --region "${REGION}" \
            --profile "${PROFILE}" \
            --output text \
            --query "StandardOutputContent"
        break
    elif [ "${STATUS}" = "Failed" ] || [ "${STATUS}" = "TimedOut" ]; then
        echo "  Install ${STATUS}."
        echo ""
        echo "--- Stderr ---"
        aws ssm get-command-invocation \
            --instance-id "${INSTANCE}" \
            --command-id "${CMD_ID}" \
            --region "${REGION}" \
            --profile "${PROFILE}" \
            --output text \
            --query "StandardErrorContent"
        exit 1
    fi
done

echo ""
echo "=== Deployment complete ==="
echo ""
echo "SSH into the instance:"
echo ""
echo "  ssh -i benchmark-ec2-key.pem ssm-user@3.239.60.116"
echo ""
echo "Then run:"
echo ""
echo "  # 1. Setup schema on both targets (scale=1):"
echo "  cd ~/test-package"
echo "  python3 tpcb_setup.py --target both --scale 1"
echo ""
echo "  # 2. Quick benchmark (30s per run):"
echo "  ./tpcb_benchmark.sh --duration 30 --target both --concurrency '1 10 100'"
echo ""
echo "  # 3. Full replication of Marc's numbers (60s, higher concurrency):"
echo "  ./tpcb_benchmark.sh --duration 60 --target both --concurrency '1 10 100 1000'"
echo ""
echo "  # 4. Generate report:"
echo "  python3 tpcb_report.py"
echo ""
echo "  # 5. Upload results to S3:"
echo "  aws s3 cp --recursive tpcb_results/ s3://${BUCKET}/tpcb_results/"
echo "  aws s3 cp tpcb_report.html s3://${BUCKET}/tpcb_report.html"
echo "  aws s3 cp --recursive tpcb_charts/ s3://${BUCKET}/tpcb_charts/"

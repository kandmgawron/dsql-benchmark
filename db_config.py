"""Database connection configuration for DSQL and Aurora Serverless v2."""

import os
import socket
import subprocess
import sys
import urllib.request

import psycopg2

# RDS global CA bundle URL — downloaded once and cached for the process
_RDS_CA_BUNDLE_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
_cached_ca_path = None

# Suppress per-connection log messages (set DB_VERBOSE=1 to enable)
_VERBOSE = os.environ.get("DB_VERBOSE", "0") == "1"

def _log(msg: str):
    if _VERBOSE:
        print(msg, file=sys.stderr)

# Default connection timeout in seconds (avoids infinite hangs)
DEFAULT_CONNECT_TIMEOUT = int(os.environ.get("DB_CONNECT_TIMEOUT", "10"))


def _get_rds_ca_bundle() -> str:
    """Download the RDS global CA bundle to a temp file (cached per process)."""
    global _cached_ca_path
    if _cached_ca_path and os.path.exists(_cached_ca_path):
        return _cached_ca_path

    # Check common CloudShell / EC2 locations first
    for candidate in ["/certs/global-bundle.pem", "/tmp/global-bundle.pem"]:
        if os.path.exists(candidate):
            _cached_ca_path = candidate
            return _cached_ca_path

    # Download to /tmp
    dest = "/tmp/global-bundle.pem"
    _log("[db_config] Downloading RDS CA bundle...")
    urllib.request.urlretrieve(_RDS_CA_BUNDLE_URL, dest)
    _cached_ca_path = dest
    return _cached_ca_path


def _check_reachable(host: str, port: int, timeout: int = 5):
    """Quick TCP check before attempting a full PG connection."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.close()
    except socket.timeout:
        raise ConnectionError(
            f"TCP connect to {host}:{port} timed out after {timeout}s. "
            f"Check that the security group allows inbound on port {port} "
            f"from your current network (CloudShell VPC, etc.)."
        )
    except OSError as e:
        raise ConnectionError(
            f"Cannot reach {host}:{port} — {e}. "
            f"Verify the hostname, port, and network/security-group rules."
        )


def get_dsql_token(endpoint: str, region: str) -> str:
    """Generate a DSQL auth token using AWS CLI."""
    try:
        result = subprocess.run(
            [
                "aws", "dsql", "generate-db-connect-admin-auth-token",
                "--hostname", endpoint,
                "--region", region,
                "--expires-in", "3600",
            ],
            capture_output=True, text=True, check=True,
        )
        return result.stdout.strip()
    except FileNotFoundError:
        raise RuntimeError(
            "AWS CLI not found. Install it or ensure it's on your PATH."
        )
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Failed to generate DSQL auth token:\n  {e.stderr.strip()}"
        )


def get_dsql_connection():
    """Return a psycopg2 connection to Aurora DSQL."""
    endpoint = os.environ.get("DSQL_ENDPOINT")
    if not endpoint:
        raise EnvironmentError("DSQL_ENDPOINT env var is not set.")

    region = os.environ.get("DSQL_REGION", "us-east-1")

    _log(f"[db_config] Connecting to DSQL at {endpoint}...")
    _check_reachable(endpoint, 5432)

    token = get_dsql_token(endpoint, region)
    try:
        conn = psycopg2.connect(
            host=endpoint,
            port=5432,
            user="admin",
            password=token,
            dbname="postgres",
            sslmode="require",
            connect_timeout=DEFAULT_CONNECT_TIMEOUT,
        )
        _log("[db_config] DSQL connected.")
        return conn
    except psycopg2.OperationalError as e:
        raise ConnectionError(f"DSQL connection failed: {e}") from e


def get_aurora_connection():
    """Return a psycopg2 connection to Aurora Serverless v2."""
    host = os.environ.get("AURORA_HOST")
    if not host:
        raise EnvironmentError("AURORA_HOST env var is not set.")
    for var in ("AURORA_USER", "AURORA_PASSWORD"):
        if not os.environ.get(var):
            raise EnvironmentError(f"{var} env var is not set.")

    port = int(os.environ.get("AURORA_PORT", "5432"))
    sslmode = os.environ.get("AURORA_SSLMODE", "verify-full")

    _log(f"[db_config] Connecting to Aurora at {host}:{port}...")
    _check_reachable(host, port)

    connect_kwargs = dict(
        host=host,
        port=port,
        user=os.environ["AURORA_USER"],
        password=os.environ["AURORA_PASSWORD"],
        dbname=os.environ.get("AURORA_DB", "postgres"),
        sslmode=sslmode,
        connect_timeout=DEFAULT_CONNECT_TIMEOUT,
    )

    # For verify-full / verify-ca, supply the RDS CA bundle
    if sslmode in ("verify-full", "verify-ca"):
        ca_path = os.environ.get("AURORA_SSLROOTCERT", _get_rds_ca_bundle())
        if not os.path.exists(ca_path):
            raise FileNotFoundError(
                f"SSL root cert not found at {ca_path}. "
                f"Set AURORA_SSLROOTCERT or ensure the RDS CA bundle is available."
            )
        connect_kwargs["sslrootcert"] = ca_path

    try:
        conn = psycopg2.connect(**connect_kwargs)
        _log("[db_config] Aurora connected.")
        return conn
    except psycopg2.OperationalError as e:
        msg = str(e).strip()
        hints = []
        if "timeout expired" in msg.lower() or "could not connect" in msg.lower():
            hints.append("Check security group inbound rules allow your IP/VPC on port 5432")
            hints.append("Verify the cluster is publicly accessible (or you're in the same VPC)")
        if "certificate" in msg.lower() or "ssl" in msg.lower():
            hints.append(f"Current sslmode={sslmode}. Try: export AURORA_SSLMODE=require")
            hints.append("Ensure the RDS CA bundle path is correct")
        if "password authentication" in msg.lower():
            hints.append("Check AURORA_USER and AURORA_PASSWORD env vars")

        hint_text = "\n  ".join(hints) if hints else "See error above."
        raise ConnectionError(
            f"Aurora connection failed:\n  {msg}\n\nTroubleshooting:\n  {hint_text}"
        ) from e

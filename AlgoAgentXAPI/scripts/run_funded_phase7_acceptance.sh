#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
API_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"  # script lives in AlgoAgentXAPI/scripts

fail() {
  printf 'Phase 7 acceptance preflight failed: %s\n' "$1" >&2
  exit 2
}

: "${FUNDED_STATE_TEST_DATABASE_URL:?Set FUNDED_STATE_TEST_DATABASE_URL to a dedicated disposable PostgreSQL database.}"
: "${FUNDED_STATE_TEST_REDIS_URL:?Set FUNDED_STATE_TEST_REDIS_URL to a dedicated Redis DB 1–15.}"

# Validate endpoints without printing credentials or complete URLs.
python - <<'PY'
import os
from urllib.parse import urlparse
from sqlalchemy.engine import make_url

raw_db = os.environ["FUNDED_STATE_TEST_DATABASE_URL"]
try:
    db = make_url(raw_db)
except Exception as exc:
    raise SystemExit("Invalid FUNDED_STATE_TEST_DATABASE_URL") from exc
name = (db.database or "").lower()
safe_markers = ("test", "scratch", "disposable", "acceptance")
unsafe_markers = ("prod", "production")
if not name or not any(marker in name for marker in safe_markers):
    raise SystemExit("Refusing DB URL: database name must clearly identify a test/scratch/disposable/acceptance database")
if any(marker in name for marker in unsafe_markers) or name in {"dev", "development", "algoagentx", "algoagentx_dev", "algoagentx_prod"}:
    raise SystemExit("Refusing DB URL: database name looks like a shared development/production database")
if not db.drivername.startswith("postgresql"):
    raise SystemExit("FUNDED_STATE_TEST_DATABASE_URL must use PostgreSQL")

redis = urlparse(os.environ["FUNDED_STATE_TEST_REDIS_URL"])
try:
    redis_db = int((redis.path or "/0").strip("/") or "0")
except ValueError as exc:
    raise SystemExit("Invalid Redis database number") from exc
if redis.scheme not in {"redis", "rediss"} or not 1 <= redis_db <= 15:
    raise SystemExit("Refusing Redis URL: use a dedicated Redis logical database numbered 1–15; DB 0 is forbidden")
print("Disposable PostgreSQL name and non-zero Redis database checks passed; endpoint values are not displayed.")
PY

# Prevent the application's default sessions from reading a developer .env database/Redis URL.
export DATABASE_URL="$FUNDED_STATE_TEST_DATABASE_URL"
export REDIS_URL="$FUNDED_STATE_TEST_REDIS_URL"
export ENV="development"  # Settings accepts development|dev|staging|production|prod; "test" fails validation
export ENVIRONMENT="test"  # Alembic dev/prod guard selector
export SMTP_ENABLED="false"
export TRADELOCKER_ORDER_EXECUTION_ENABLED="false"

cd "$API_ROOT"

python - <<'PY'
import importlib.util
required = ("pytest", "pytest_asyncio", "sqlalchemy", "asyncpg", "redis", "jose", "alembic")
missing = [name for name in required if importlib.util.find_spec(name) is None]
if missing:
    raise SystemExit("Missing backend test dependencies: " + ", ".join(missing) + ". Install the pinned AlgoAgentXAPI/requirements.txt dependencies in this test environment.")
PY

printf '\nRunning Funded V1 Phase 1–6 acceptance and backend regression suite.\n'
printf 'Broker execution is explicitly disabled for this test process.\n\n'
python -m pytest -ra -q tests

#!/usr/bin/env bash
# One-shot health report: containers, readiness with its per-check breakdown,
# and the migration head the database actually carries.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a && . ./.env && set +a

compose() { docker compose -f compose.deploy.yaml --env-file .env "$@"; }

compose ps
echo "--- /health/live ---"
curl -fsS "http://127.0.0.1:${PLS_WEB_PORT:-8000}/health/live"; echo
echo "--- /health/ready ---"
# Not -f: a 503 is a result to read, not an error to hide. The body names which
# check failed.
curl -sS -o /tmp/pls-ready.json -w 'HTTP %{http_code}\n' \
  "http://127.0.0.1:${PLS_WEB_PORT:-8000}/health/ready"
cat /tmp/pls-ready.json; echo
echo "--- alembic head in the database ---"
compose exec -T postgres psql -tA --username "${PLS_DB_USER}" --dbname "${PLS_DB_NAME}" \
  -c 'SELECT version_num FROM alembic_version'

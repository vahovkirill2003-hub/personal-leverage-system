#!/usr/bin/env bash
# Restore a dump into a SIBLING database and verify it. Never overwrites the
# live one (`21` §3 шаг 2: restore into a separate instance, do not switch).
#
#   ./restore.sh /var/backups/pls/pls-20260911T120000Z.dump [target_db]
#
# Switching the application over to the restored database is a separate, manual
# decision: it requires the integrity scan, the object check and the post-restore
# reconciliation of `21` §3 шаги 3–5, which this script does not do and does not
# pretend to do.
set -euo pipefail

DUMP="${1:?usage: restore.sh <dump-file> [target-db]}"
cd "$(dirname "$0")/.."
set -a && . ./.env && set +a
TARGET_DB="${2:-${PLS_DB_NAME}_restore_$(date -u +%Y%m%d%H%M%S)}"

if ! sha256sum --check --status <(grep -F "$(basename "${DUMP}")" "${PLS_BACKUP_DIR:-/var/backups/pls}/MANIFEST.sha256" | tail -1); then
  echo "refusing to restore: the dump does not match its recorded hash" >&2
  exit 1
fi

compose() { docker compose -f compose.deploy.yaml --env-file .env "$@"; }

compose exec -T postgres createdb --username "${PLS_DB_USER}" "${TARGET_DB}"
compose exec -T postgres pg_restore --username "${PLS_DB_USER}" --dbname "${TARGET_DB}" --no-owner < "${DUMP}"

echo "--- restored into ${TARGET_DB}; row counts of the ledger ---"
compose exec -T postgres psql --username "${PLS_DB_USER}" --dbname "${TARGET_DB}" -c \
  "SELECT 'case_record' AS t, count(*) FROM case_record
   UNION ALL SELECT 'event', count(*) FROM event
   UNION ALL SELECT 'state_transition', count(*) FROM state_transition
   UNION ALL SELECT 'command_receipt', count(*) FROM command_receipt
   UNION ALL SELECT 'pre_experiment_dismissal', count(*) FROM pre_experiment_dismissal;"

echo "restore ok into ${TARGET_DB} (live database untouched)"

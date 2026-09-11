#!/usr/bin/env bash
# Logical dump of the test database, with its hash recorded next to it.
#
# `21` §2 asks for a daily independent logical dump whose hash and size are
# recorded, and for its readability to be exercised rather than assumed. The
# hash is written here; deploy/scripts/restore.sh is what exercises it.
set -euo pipefail

cd "$(dirname "$0")/.."
set -a && . ./.env && set +a

BACKUP_DIR="${PLS_BACKUP_DIR:-/var/backups/pls}"
KEEP="${PLS_BACKUP_KEEP:-14}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
TARGET="${BACKUP_DIR}/pls-${STAMP}.dump"

mkdir -p "${BACKUP_DIR}"
umask 077

# --format=custom so restore can be selective and parallel; the dump is written
# through the container so the client version always matches the server's.
docker compose -f compose.deploy.yaml --env-file .env exec -T postgres \
  pg_dump --format=custom --no-owner --username "${PLS_DB_USER}" "${PLS_DB_NAME}" > "${TARGET}"

sha256sum "${TARGET}" | tee -a "${BACKUP_DIR}/MANIFEST.sha256"
stat -c '%n %s bytes' "${TARGET}"

# Keep the last N dumps. Deletion is by age within this directory only.
ls -1t "${BACKUP_DIR}"/pls-*.dump 2>/dev/null | tail -n "+$((KEEP + 1))" | xargs -r rm --

echo "backup ok: ${TARGET}"

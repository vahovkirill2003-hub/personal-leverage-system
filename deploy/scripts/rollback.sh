#!/usr/bin/env bash
# Roll the application back to the previous image. Schema is NOT rolled back.
#
# `21` §1: rollback is the previous digest; migrations are not reversed and a
# forward-fix task is recorded instead. This script therefore refuses a rollback
# to an image whose expected migration head is older than what the database
# already carries — that combination is not a rollback, it is a release running
# against a schema it has never seen.
set -euo pipefail

PREVIOUS="${1:?usage: rollback.sh <image-digest-or-tag>}"
cd "$(dirname "$0")/.."
set -a && . ./.env && set +a

compose() { docker compose -f compose.deploy.yaml --env-file .env "$@"; }

applied="$(compose exec -T postgres psql -tA --username "${PLS_DB_USER}" --dbname "${PLS_DB_NAME}" \
  -c 'SELECT version_num FROM alembic_version' | tr -d '[:space:]')"
expected="$(docker run --rm --entrypoint python "${PREVIOUS}" -c \
  'import os; print(os.environ.get("PLS_EXPECTED_MIGRATION_HEAD", ""))' || true)"

echo "database head:        ${applied}"
echo "previous image head:  ${expected:-<not baked into the image>}"

if [ -n "${expected}" ] && [ "${expected}" != "${applied}" ]; then
  cat >&2 <<MSG
refusing: the previous image expects ${expected}, the database is on ${applied}.
Migrations are forward-only (\`21\` §1). Either restore the database from the
backup taken before the upgrade, or record a forward-fix task. Rolling the
application back alone would leave it serving a schema it does not expect.
MSG
  exit 1
fi

sed -i.bak "s|^PLS_IMAGE=.*|PLS_IMAGE=${PREVIOUS}|" .env
compose up -d --wait web worker scheduler
compose ps
echo "rolled back to ${PREVIOUS}; previous .env saved as .env.bak"

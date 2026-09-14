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
# The head the previous image expects is the head of the migrations *inside* it.
# Reading PLS_EXPECTED_MIGRATION_HEAD from the image would always come back
# empty: that variable lives in .env, not in the build, so the check below would
# pass for every image and protect nothing.
expected="$(docker run --rm --entrypoint alembic "${PREVIOUS}" heads 2>/dev/null \
  | awk '{print $1}' | head -1)"

echo "database head:        ${applied}"
echo "previous image head:  ${expected:-<could not be read from the image>}"

if [ -z "${expected}" ]; then
  echo "refusing: could not read the migration head from ${PREVIOUS}" >&2
  exit 1
fi

if [ "${expected}" != "${applied}" ]; then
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

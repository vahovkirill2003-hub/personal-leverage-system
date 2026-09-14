#!/usr/bin/env bash
# The deployment check: a command must survive the process that ran it.
#
#   1. run a command through execute_trigger and keep its outcome
#   2. restart every container
#   3. run the same command with the same idempotency key
#   4. the outcome must be identical and the effects must exist exactly once
#   5. two connections running that command together must agree
#   6. a backup must restore and read back
#
# Everything it writes is synthetic and confined to the test database.
set -euo pipefail

cd "$(dirname "$0")/.."
set -a && . ./.env && set +a

compose() { docker compose -f compose.deploy.yaml --env-file .env "$@"; }
# The smoke entry point runs inside the web image, on the compose network.
smoke() { compose run --rm --no-deps -T web python -m pls.processes.smoke "$@"; }

KEY="smoke-$(date -u +%Y%m%d%H%M%S)"
echo "### 1. first run (key ${KEY})"
FIRST="$(smoke submit --key "${KEY}")"
echo "${FIRST}"
CASE_ID="$(echo "${FIRST}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["case_id"])')"

echo "### 2. restart"
compose restart web worker scheduler
compose up -d --wait web

echo "### 3. same command, same key"
SECOND="$(smoke submit --key "${KEY}")"
echo "${SECOND}"

echo "### 4. the outcome is the same and the effects happened once"
python3 - "${FIRST}" "${SECOND}" <<'PY'
import json, sys
first, second = (json.loads(argument) for argument in sys.argv[1:3])
replayed = second.pop("replayed"); first.pop("replayed")
assert first == second, f"the repeat returned a different outcome:\n{first}\n{second}"
assert replayed is True, "the repeat was executed again instead of replayed"
print("outcome identical, second run replayed")
PY
COUNTS="$(smoke counts --case "${CASE_ID}")"
echo "${COUNTS}"
python3 - "${COUNTS}" <<'PY'
import json, sys
counts = json.loads(sys.argv[1])
expected = {"case_record": 1, "event": 1, "state_transition": 1, "command_receipt": 1}
assert counts == expected, f"effects are not exactly one of each: {counts}"
print("effects exactly once")
PY

echo "### 5. two connections, one command"
CONC="$(smoke concurrent --key "conc-${KEY}")"
echo "${CONC}"
python3 - "${CONC}" <<'PY'
import json, sys
report = json.loads(sys.argv[1])
assert not report["failures"], f"a concurrent run failed: {report['failures']}"
one, two = report["outcomes"]
assert one["case_id"] == two["case_id"], "the concurrent runs created different cases"
assert sum(o["replayed"] for o in report["outcomes"]) == 1, "exactly one run should replay"
print("concurrent repeat agreed on one outcome")
PY

echo "### 6. backup and restore"
./scripts/backup.sh
LATEST="$(ls -1t "${PLS_BACKUP_DIR:-/var/backups/pls}"/pls-*.dump | head -1)"
./scripts/restore.sh "${LATEST}" "${PLS_DB_NAME}_smoke_restore"

echo "### smoke ok"

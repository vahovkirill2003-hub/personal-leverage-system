#!/usr/bin/env bash
# Cut outbound access for the test containers only.
#
# The rules go into DOCKER-USER, the chain Docker consults for traffic it
# **forwards** for containers. That is the whole point of choosing it: the host's
# own traffic — SSH in, package updates, anything else the machine does — travels
# the INPUT and OUTPUT chains and is not touched here. Other Docker projects are
# not touched either: every rule is matched on this project's subnet.
#
# What stays reachable: the compose network itself, because `web` talks to
# `postgres` over it. Everything beyond it is dropped, and the drop is verified
# from inside a container rather than assumed.
#
#   ./egress-lockdown.sh apply | verify | remove
set -euo pipefail

cd "$(dirname "$0")/.."
set -a && . ./.env && set +a

SUBNET="${PLS_TEST_SUBNET:-172.31.240.0/24}"
COMMENT="pls-test-egress"

compose() { docker compose -f compose.deploy.yaml --env-file .env "$@"; }

require_root() {
  [ "$(id -u)" -eq 0 ] || { echo "run as root: iptables needs it" >&2; exit 1; }
}

apply_rules() {
  require_root
  remove_rules quiet
  # Order matters: the accept for intra-network traffic is inserted after the
  # drop is appended, so it is consulted first.
  iptables -I DOCKER-USER 1 -s "${SUBNET}" -d "${SUBNET}" -m comment --comment "${COMMENT}" -j RETURN
  iptables -I DOCKER-USER 2 -s "${SUBNET}" -m comment --comment "${COMMENT}" -j DROP
  echo "egress dropped for ${SUBNET} (intra-network traffic kept)"
  iptables -L DOCKER-USER -n --line-numbers | grep -F "${COMMENT}" || true
}

remove_rules() {
  require_root
  while iptables -L DOCKER-USER -n --line-numbers | grep -qF "${COMMENT}"; do
    line="$(iptables -L DOCKER-USER -n --line-numbers | grep -F "${COMMENT}" | head -1 | awk '{print $1}')"
    iptables -D DOCKER-USER "${line}"
  done
  [ "${1:-}" = "quiet" ] || echo "egress rules for ${COMMENT} removed"
}

verify() {
  echo "--- from inside a container: the database must be reachable ---"
  compose run --rm --no-deps -T web python - <<'PY'
import os, psycopg
url = os.environ["DATABASE_URL"]
with psycopg.connect(url, connect_timeout=5) as connection:
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)
print("database reachable: OK")
PY

  echo "--- from inside a container: the outside must not be ---"
  # A raw TCP connect, so the result is about the network and not about a
  # library's error handling. Success here is a failed lockdown.
  compose run --rm --no-deps -T web python - <<'PY'
import socket
for host, port in (("api.telegram.org", 443), ("1.1.1.1", 443)):
    try:
        socket.create_connection((host, port), timeout=5).close()
        raise SystemExit(f"egress NOT blocked: {host}:{port} answered")
    except OSError as error:
        print(f"{host}:{port} blocked ({type(error).__name__})")
print("egress blocked: OK")
PY
}

case "${1:?usage: egress-lockdown.sh apply|verify|remove}" in
  apply) apply_rules ;;
  verify) verify ;;
  remove) remove_rules ;;
  *) echo "unknown action: $1" >&2; exit 2 ;;
esac

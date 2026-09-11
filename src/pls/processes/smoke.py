"""Deployment smoke check: run a real command and read what it produced.

This is an **operator entry point, not a command**. It registers nothing and
writes nothing of its own: every effect it produces comes from
`execute_trigger`, the one public way to run a rule (`17 v0.4` §3.1). Its own
SQL is read-only, so a deployment check cannot leave state behind that no
command accounts for.

What it is for is the property a deployment has to demonstrate and a unit test
cannot: that a command survives the process it ran in. Run `submit` once, restart
the containers, run it again with the same idempotency key, and the second run
must return the first one's outcome without creating a second case. The outcome
is printed as JSON so the shell can compare the two runs literally rather than
by eye.

Only rules that touch nothing outside the database are used: creating a case and
dismissing an entry administratively. No expense, no external action, no
notification — and none is possible anyway, since this build contains no
outbound network code at all.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from typing import Any
from uuid import UUID

import psycopg

from pls.state_machine.executive import ExecutionResult, TriggerCommand, execute_trigger

SYNTHETIC_CASE = {
    "message_ref": "synthetic://smoke/message",
    "materials_ref": "synthetic://smoke/materials",
    "baseline_ref": "synthetic://smoke/baseline",
    "timezone": "Asia/Yekaterinburg",
}

SYNTHETIC_DISMISSAL = {
    "ground": "OUT_OF_DOMAIN",
    "original_request_ref": "synthetic://smoke/request",
    "reason": "синтетическая проверка развёртывания",
    "actual_system_time_sec": 1,
}


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        raise SystemExit(2)
    return url


def _as_json(result: ExecutionResult) -> dict[str, Any]:
    return {
        "rule_id": result.rule_id,
        "outcome_kind": result.outcome_kind.value,
        "case_id": str(result.case_id),
        "event_id": str(result.event_id),
        "transition_id": None if result.transition_id is None else str(result.transition_id),
        "from_state": result.from_state,
        "to_state": result.to_state,
        "case_version_before": result.case_version_before,
        "case_version_after": result.case_version_after,
        "replayed": result.replayed,
    }


def _submit(connection: psycopg.Connection, key: str) -> ExecutionResult:
    return execute_trigger(
        connection,
        TriggerCommand(
            trigger_id="CASE_SUBMITTED",
            actor_type="user",
            idempotency_key=key,
            payload=SYNTHETIC_CASE,
        ),
    )


def _dismiss(connection: psycopg.Connection, key: str, case_id: UUID, version: int):
    return execute_trigger(
        connection,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key=key,
            case_id=case_id,
            expected_case_version=version,
            payload=SYNTHETIC_DISMISSAL,
        ),
    )


def _counts(connection: psycopg.Connection, case_id: UUID) -> dict[str, int]:
    """Read-only: what the command left behind, counted from the canonical rows."""
    with connection.cursor() as cursor:
        counts = {}
        for table in ("case_record", "event", "state_transition", "command_receipt"):
            column = "id" if table == "case_record" else "case_id"
            cursor.execute(
                f"SELECT count(*) FROM {table} WHERE {column} = %s",  # noqa: S608 - fixed names
                (case_id,),
            )
            counts[table] = cursor.fetchone()[0]
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PLS deployment smoke check")
    parser.add_argument("action", choices=("submit", "dismiss", "concurrent", "counts", "receipt"))
    parser.add_argument("--key", default="smoke-1", help="idempotency key of the command")
    parser.add_argument("--case", help="case id, for dismiss and counts")
    parser.add_argument("--version", type=int, default=1, help="expected case version")
    arguments = parser.parse_args(argv)
    url = _database_url()

    if arguments.action == "concurrent":
        # Two connections entering the same command together: the deployment's
        # own version of the concurrency test, run against the real database.
        barrier = threading.Barrier(2)
        outcomes: list[dict[str, Any]] = []
        failures: list[str] = []

        def run() -> None:
            connection = psycopg.connect(url)
            try:
                barrier.wait(timeout=10)
                outcomes.append(_as_json(_submit(connection, arguments.key)))
            except Exception as error:  # noqa: BLE001 - reported, not swallowed
                failures.append(f"{type(error).__name__}: {error}")
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        print(json.dumps({"outcomes": outcomes, "failures": failures}, ensure_ascii=False))
        return 0 if not failures and len(outcomes) == 2 else 1

    connection = psycopg.connect(url)
    try:
        if arguments.action == "submit":
            print(json.dumps(_as_json(_submit(connection, arguments.key)), ensure_ascii=False))
        elif arguments.action == "dismiss":
            result = _dismiss(connection, arguments.key, UUID(arguments.case), arguments.version)
            print(json.dumps(_as_json(result), ensure_ascii=False))
        elif arguments.action == "counts":
            print(json.dumps(_counts(connection, UUID(arguments.case)), ensure_ascii=False))
        else:  # receipt
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT outcome_ref FROM command_receipt"
                    " WHERE command_type = %s AND idempotency_key = %s",
                    ("CASE_SUBMITTED", arguments.key),
                )
                row = cursor.fetchone()
            print(row[0] if row else "")
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""The diagnostic view's agent-run section (`21` §4, architecture §13.4).

The existing suite checks that the heading is present. It does not check that
the rows are this case's runs, or that the call count is the number of
`model_call` rows rather than a constant. An operator reading another case's
run, or a run shown with the wrong call count, would chase the wrong work.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
from uuid import UUID

import psycopg
import pytest

from pls.event_ledger import EventRecord, append_event
from pls.ids import uuid7
from pls.observability.diagnostic_view import read_case, render

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the diagnostic view tests",
)


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.close()


def seed_case(connection: psycopg.Connection) -> UUID:
    case_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)
            VALUES (%s, 'EXECUTION', 1, 'std', 'UTC')
            """,
            (case_id,),
        )
        append_event(cursor, EventRecord(type="CASE_SUBMITTED", actor_type="user", case_id=case_id))
    connection.commit()
    return case_id


def _insert_run(cursor: psycopg.Cursor, case_id: UUID, *, role: str, calls: int) -> UUID:
    package_id, run_id = uuid7(), uuid7()
    package_hash = f"{uuid7().hex}{uuid7().hex}"
    cursor.execute(
        """
        INSERT INTO context_package
          (id, role, case_id, manifest, policy_version, package_hash, classification)
        VALUES (%s, %s, %s, '{}', 'synthetic-v1', %s, 'synthetic')
        """,
        (package_id, role, case_id, package_hash),
    )
    cursor.execute(
        """
        INSERT INTO agent_run
          (id, case_id, role, purpose, attempt, context_package_id, allowed_tools,
           budget, deadline, status)
        VALUES (%s, %s, %s, 'verification', 1, %s, '[]', '{}', now() + interval '1 hour',
                'completed')
        """,
        (run_id, case_id, role, package_id),
    )
    for index in range(calls):
        cursor.execute(
            """
            INSERT INTO model_call
              (id, agent_run_id, provider_adapter, model_alias, contract_version,
               context_package_hash, stateless, data_policy_version,
               data_policy_effective_date, tool_permissions, store_params,
               started_at, usage)
            VALUES (%s, %s, 'synthetic', 'synthetic-model', 'synthetic-v1',
                    %s, true, 'synthetic-v1', '2026-09-01', '{}', '{}',
                    now(), '{}')
            """,
            (uuid7(), run_id, f"{index:064x}"),
        )
    return run_id


def test_the_view_shows_this_cases_runs_and_their_call_counts(
    db: psycopg.Connection, migrated_database: str
) -> None:
    case_id = seed_case(db)
    other = seed_case(db)
    with db.cursor() as cursor:
        mine = _insert_run(cursor, case_id, role="analyst", calls=2)
        foreign = _insert_run(cursor, other, role="reviewer", calls=1)
    db.commit()

    operator = psycopg.connect(migrated_database)
    try:
        diagnostic = read_case(operator, case_id)
    finally:
        operator.close()

    assert diagnostic.runs_and_calls == ((mine, "analyst", "verification", "completed", 2),)
    text = render(diagnostic)
    assert str(mine) in text
    assert "calls=2" in text
    assert str(foreign) not in text
    assert "reviewer" not in text

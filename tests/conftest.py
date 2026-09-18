"""Ownership of the test database: what a run creates, the run removes.

Every database-backed module used to migrate the database itself and then leave
its rows behind. Nothing owned them, so a second run on the same database met
the first run's data: deterministic case ids collided on `case_record_pkey`, and
the fixed idempotency keys of the executive tests named commands that had been
issued against other cases — refused, correctly, by the application.

One session-scoped fixture now migrates the schema and, when the session ends,
removes exactly what the session put there. pytest runs that finaliser after a
failing or erroring test too, so an aborted run cleans up after itself.

Deliberately not done here: randomising the ids that collide (that hides the
absence of an owner), swallowing the conflicts, and dropping or recreating the
database around each run (that replaces ownership with a bigger hammer, and the
collisions would return the moment two runs shared one database). Application
code is untouched: nothing here changes how a command commits.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from alembic import command as alembic_command
from alembic.config import Config
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

#: The tables the tests write to, named one by one rather than discovered.
#:
#: Discovery would empty whatever happened to share the schema, and `CASCADE`
#: would extend that reach to tables nobody listed — a foreign table referencing
#: `case_record` would be emptied without anyone deciding so. Because the list is
#: complete, one `TRUNCATE` over all of them satisfies every foreign key between
#: them, and `CASCADE` is not needed at all: PostgreSQL refuses the statement if
#: a referencing table is missing from the list, which turns a schema addition
#: into a loud failure rather than a silent gap. `test_fixture_ownership.py`
#: pins the list against the migrated schema so it cannot drift unnoticed.
PLS_TABLES = (
    "active_experiment_slot",
    "agent_run",
    "area_record",
    "artifact",
    "authority_grant",
    "carry_forward",
    "case_record",
    "closure",
    "command_receipt",
    "condition_record",
    "consent",
    "context_package",
    "cost_envelope",
    "cost_record",
    "coverage_cell",
    "cycle_review_record",
    "data_policy_registry",
    "decision_intent",
    "decision_update",
    "defect",
    "dossier",
    "dossier_revision",
    "event",
    "evidence",
    "evidence_retention_policy",
    "expense",
    "experiment_anchor",
    "external_action",
    "fact_record",
    "finding",
    "gate_attempt",
    "gate_record",
    "gate_review_session",
    "inbox",
    "late_evidence",
    "linked_case",
    "model_call",
    "outbox",
    "pre_experiment_dismissal",
    "preparation_interval",
    "price_catalog",
    "review_stop_record",
    "state_transition",
    "time_grant",
    "timer",
    "workload_ledger",
)

SCHEMA = "public"

#: Key of the advisory lock that admits one run per database. Arbitrary but
#: fixed: two runs agree on it because it is written here, and it is namespaced
#: by the database itself, since an advisory lock lives in the database it was
#: taken in.
RUN_LOCK_KEY = 0x504C5301


def alembic_config() -> Config:
    """The project's alembic config, with its paths resolved against the repository.

    `alembic.ini` names `script_location` and `prepend_sys_path` relatively, and
    alembic resolves them against the working directory. Every normal run starts
    at the repository root so this never showed; a run started anywhere else
    would fail to find the migrations. Pinning them here makes the migration
    independent of where pytest was invoked from.
    """
    config = Config(ROOT / "alembic.ini")
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("prepend_sys_path", str(ROOT))
    return config


def _qualified(table: str) -> sql.Identifier:
    return sql.Identifier(SCHEMA, table)


def non_empty_tables(connection: psycopg.Connection) -> tuple[str, ...]:
    """Which of the PLS tables hold rows right now, counted rather than estimated.

    `pg_stat_user_tables` is a statistics view and lags behind; a leftover row it
    has not counted yet is exactly the row that breaks the next run.
    """
    parts = [
        sql.SQL("SELECT {name} AS t, count(*) AS c FROM {table}").format(
            name=sql.Literal(table), table=_qualified(table)
        )
        for table in PLS_TABLES
    ]
    query = sql.SQL("SELECT t FROM ({union}) AS counted WHERE c > 0 ORDER BY t").format(
        union=sql.SQL(" UNION ALL ").join(parts)
    )
    with connection.cursor() as cursor:
        return tuple(name for (name,) in cursor.execute(query).fetchall())


def remove_test_data(connection: psycopg.Connection) -> None:
    """Empty the listed PLS tables, and nothing else.

    `TRUNCATE` and not `DELETE` because the schema is append-only by design: row
    triggers reject `DELETE` on `event`, `command_receipt` and the rest, and
    those triggers are under test. `TRUNCATE` is a different statement, none of
    the guards intercept it, and weakening a guard so the tests could clean up
    after themselves would be removing the thing being verified.

    No `CASCADE`: every table is named, so the statement never reaches one that
    is not.
    """
    statement = sql.SQL("TRUNCATE {tables} RESTART IDENTITY").format(
        tables=sql.SQL(", ").join(_qualified(table) for table in PLS_TABLES)
    )
    with connection.cursor() as cursor:
        cursor.execute(statement)
    connection.commit()


@pytest.fixture(scope="session")
def data_ownership() -> SimpleNamespace:
    """The cleanup helpers, reachable from a test without importing this module.

    `tests` is not a package, so a test cannot import `tests.conftest`; handing
    the helpers over as a fixture keeps the promise of this file checkable
    without turning the test tree into one.
    """
    return SimpleNamespace(
        tables=PLS_TABLES,
        schema=SCHEMA,
        run_lock_key=RUN_LOCK_KEY,
        non_empty_tables=non_empty_tables,
        remove_test_data=remove_test_data,
    )


@pytest.fixture(scope="session")
def migrated_database() -> str:
    """The one migrated database of the run, emptied when the run ends."""
    if not TEST_DATABASE_URL:
        pytest.skip("PLS_TEST_DATABASE_URL is required for database-backed tests")

    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    lock: psycopg.Connection | None = None
    try:
        # First, before the schema is touched and before anything is emptied:
        # this database admits one run at a time. Two runs sharing it would
        # interleave migrations and truncate each other's rows mid-test, and the
        # failures would read as anything but a second run.
        lock = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
        with lock.cursor() as cursor:
            held = cursor.execute("SELECT pg_try_advisory_lock(%s)", (RUN_LOCK_KEY,)).fetchone()[0]
        if not held:
            raise pytest.UsageError(
                "another test run already holds this database"
                f" ({_database_name(TEST_DATABASE_URL)}). Runs are not parallel: one"
                " owns the data at a time. Wait for it to finish, or point"
                " PLS_TEST_DATABASE_URL at a database of your own."
            )

        alembic_command.upgrade(alembic_config(), "head")

        left_over = non_empty_tables(lock)
        if left_over:
            # Reported, not cleaned. What these rows are cannot be known from
            # here, and emptying an unknown table is not this fixture's call.
            raise pytest.UsageError(
                "the test database is not empty: rows are present in "
                + ", ".join(left_over)
                + ". A run removes its own data when it ends, so the possible causes"
                " are a previous run that did not reach its finaliser (the process"
                " was killed, the machine lost power), a database that is shared"
                " with something other than this suite, or data seeded by hand."
                " Check what those rows are before removing anything; the suite"
                " does not empty data it did not write."
            )
    except BaseException:
        _release(lock)
        _restore(previous)
        raise

    # From here the session owns every row in the listed tables.
    try:
        yield TEST_DATABASE_URL
    finally:
        try:
            remove_test_data(lock)
        finally:
            _release(lock)
            _restore(previous)


def _database_name(dsn: str) -> str:
    return psycopg.conninfo.conninfo_to_dict(dsn).get("dbname", "?")


def _release(lock: psycopg.Connection | None) -> None:
    if lock is None:
        return
    try:
        with lock.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", (RUN_LOCK_KEY,))
    finally:
        lock.close()


def _restore(previous: str | None) -> None:
    if previous is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = previous

"""Ownership of the test database: what a run creates, the run removes.

Every database-backed module used to migrate the database itself and then leave
its rows behind. Nothing owned them, so a second run on the same database met
the first run's data: deterministic case ids collided on `case_record_pkey`, and
the fixed idempotency keys of the executive tests named commands that had been
issued against other cases — refused, correctly, by the application.

The fix is ownership rather than avoidance. One session-scoped fixture migrates
the schema and, when the session ends, removes exactly what the session put
there. pytest runs that finaliser after a failing or erroring test too, so an
aborted run cleans up after itself; only a killed process can skip it, and for
that case the same fixture refuses to start on a dirty database instead of
letting it surface twenty tests later as a unique-constraint violation.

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

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

#: Alembic's own bookkeeping is the schema, not test data: it is migrated, never
#: written by a test, and truncating it would leave the database unversioned.
NOT_TEST_DATA = frozenset({"alembic_version"})


def domain_tables(connection: psycopg.Connection) -> tuple[str, ...]:
    with connection.cursor() as cursor:
        rows = cursor.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
        ).fetchall()
    return tuple(name for (name,) in rows if name not in NOT_TEST_DATA)


def non_empty_tables(connection: psycopg.Connection) -> tuple[str, ...]:
    """Tables that hold rows right now, counted rather than estimated.

    `pg_stat_user_tables` is a statistics view and lags behind; a leftover row it
    has not counted yet is exactly the row that breaks the next run.
    """
    tables = domain_tables(connection)
    if not tables:
        return ()
    union = " UNION ALL ".join(
        f"SELECT '{name}' AS t, count(*) AS c FROM {name}" for name in tables
    )
    with connection.cursor() as cursor:
        rows = cursor.execute(f"SELECT t FROM ({union}) counted WHERE c > 0 ORDER BY t").fetchall()
    return tuple(name for (name,) in rows)


def remove_test_data(connection: psycopg.Connection) -> None:
    """Empty every table the tests write to.

    `TRUNCATE` and not `DELETE` because the schema is append-only by design: row
    triggers reject `DELETE` on `event`, `command_receipt` and the rest, and
    those triggers are under test. `TRUNCATE` is a different statement, none of
    the guards intercept it, and weakening a guard so the tests could clean up
    after themselves would be removing the thing being verified.
    """
    tables = domain_tables(connection)
    if not tables:
        return
    with connection.cursor() as cursor:
        cursor.execute(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE")
    connection.commit()


@pytest.fixture(scope="session")
def data_ownership() -> SimpleNamespace:
    """The cleanup helpers, reachable from a test without importing this module.

    `tests` is not a package, so a test cannot import `tests.conftest`; handing
    the helpers over as a fixture keeps the promise of this file checkable
    without turning the test tree into one.
    """
    return SimpleNamespace(
        domain_tables=domain_tables,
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
    try:
        alembic_command.upgrade(Config(ROOT / "alembic.ini"), "head")
        with psycopg.connect(TEST_DATABASE_URL) as connection:
            left_over = non_empty_tables(connection)
        if left_over:
            # Refused, and deliberately not cleaned: this session never owned
            # those rows, and quietly emptying them would turn "a previous run
            # was killed" into something nobody ever sees.
            raise pytest.UsageError(
                "the test database still holds rows from an earlier run in "
                + ", ".join(left_over)
                + ". A run removes its own data when it ends, so this means a run was"
                " killed before it could. Empty those tables once — for example"
                " `TRUNCATE <table>, … RESTART IDENTITY CASCADE` — and runs will clean"
                " up after themselves again."
            )
    except BaseException:
        _restore(previous)
        raise

    # From here the session owns every row in the database.
    try:
        yield TEST_DATABASE_URL
    finally:
        try:
            with psycopg.connect(TEST_DATABASE_URL) as connection:
                remove_test_data(connection)
        finally:
            _restore(previous)


def _restore(previous: str | None) -> None:
    if previous is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = previous

"""The promise `conftest.py` makes, checked without disturbing the suite.

Two different things are verified here, and the second one is why this file
exists at all.

The cheap one is drift: the cleanup works from a hand-written list of tables, so
a migration that adds a table must add it to that list, and nothing here may
empty a table nobody named.

The real one is the lifecycle. The finaliser cannot be exercised from inside the
run it belongs to — it runs when that run ends, and calling the cleanup by hand
mid-suite would empty the shared database under the other tests. So it is
observed from outside: a whole pytest process is started against a database of
its own, its test commits a row, the process ends, and only then is the database
inspected. That the assertion binds is checked too, by running the same probe
against a copy of `conftest.py` whose finaliser has been disabled: the row must
survive, or the check would pass no matter what the finaliser did.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[1]
CONFTEST = ROOT / "tests" / "conftest.py"
TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the fixture ownership tests",
)

#: The probe run gets a database of its own, so nothing it truncates can be a
#: row belonging to the suite that started it.
PROBE_DATABASE = "pls_fixture_lifecycle_probe"

PROBE_TEST = """
import psycopg


def test_commits_a_row(migrated_database: str) -> None:
    with psycopg.connect(migrated_database) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO public.case_record"
                " (id, current_state, case_version, depth_level, timezone)"
                " VALUES ('01990000-0000-7000-8000-00000000fee1', 'INTAKE', 1, 'std', 'UTC')"
            )
        connection.commit()
    if {fail}:
        raise AssertionError("the probe fails on purpose, after the row was committed")
"""


def _with_database(name: str) -> str:
    """The configured URL pointing at another database, still as a URL.

    Kept in URL form deliberately: alembic hands the value to SQLAlchemy, which
    parses URLs and not psycopg's keyword/value form.
    """
    parsed = urlsplit(TEST_DATABASE_URL)
    return urlunsplit(parsed._replace(path=f"/{name}"))


@pytest.fixture()
def probe_database() -> str:
    """A database created and dropped for one probe run, shared with nothing."""
    try:
        with psycopg.connect(_with_database("postgres"), autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{PROBE_DATABASE}" WITH (FORCE)')
            admin.execute(f'CREATE DATABASE "{PROBE_DATABASE}"')
    except psycopg.Error as error:
        pytest.skip(f"cannot create a database for the probe run: {error}")
    try:
        yield _with_database(PROBE_DATABASE)
    finally:
        with psycopg.connect(_with_database("postgres"), autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{PROBE_DATABASE}" WITH (FORCE)')


def _run_probe(
    tmp_path: Path, dsn: str, *, fail: bool = False, disable_cleanup: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run one pytest process against `dsn`, with its own copy of `conftest.py`.

    The copy is what lets the negative case exist: the finaliser is disabled in
    the copy, never in the file the suite itself uses. `ROOT` is pinned in the
    copy because it is resolved from the file's own location, and the copy does
    not live in the repository.
    """
    source = CONFTEST.read_text()
    source = source.replace(
        "ROOT = Path(__file__).resolve().parents[1]",
        f"ROOT = Path({str(ROOT)!r})",
        1,
    )
    if disable_cleanup:
        disabled = source.replace(
            "            remove_test_data(lock)",
            "            pass  # finaliser disabled for the negative case",
            1,
        )
        assert disabled != source, "the finaliser call moved; the negative case is not disabling it"
        source = disabled

    (tmp_path / "conftest.py").write_text(source)
    (tmp_path / "test_probe.py").write_text(PROBE_TEST.format(fail=fail))

    environment = dict(os.environ)
    environment["PLS_TEST_DATABASE_URL"] = dsn
    environment.pop("DATABASE_URL", None)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "src"), environment.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)

    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        capture_output=True,
        text=True,
        env=environment,
        cwd=tmp_path,
        timeout=300,
    )


def _committed_rows(dsn: str) -> int:
    with psycopg.connect(dsn) as connection:
        with connection.cursor() as cursor:
            return cursor.execute("SELECT count(*) FROM public.case_record").fetchone()[0]


# --- the list of tables is the whole list, and only PLS tables ------------


def test_the_cleanup_list_matches_the_migrated_schema(
    migrated_database: str, data_ownership
) -> None:
    """A table added by a migration must be added to the list, loudly.

    Discovery would have kept this test green while quietly extending the
    cleanup over whatever else shared the schema; the point of the hand-written
    list is that a schema change has to be noticed.
    """
    with psycopg.connect(migrated_database) as connection:
        with connection.cursor() as cursor:
            present = {
                name
                for (name,) in cursor.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = %s",
                    (data_ownership.schema,),
                ).fetchall()
            }

    listed = set(data_ownership.tables)
    assert listed <= present, f"listed but absent from the schema: {sorted(listed - present)}"
    assert present - listed == {"alembic_version"}, (
        "tables in the schema that the cleanup would leave behind: "
        f"{sorted(present - listed - {'alembic_version'})}"
    )


def test_the_schema_version_is_not_treated_as_test_data(data_ownership) -> None:
    """Truncating `alembic_version` would leave the database unversioned.

    The next run would then migrate from scratch over existing tables and fail
    on the first `CREATE TABLE`.
    """
    assert "alembic_version" not in data_ownership.tables


# --- the finaliser, observed from outside the run it belongs to -----------


@pytest.mark.parametrize("fail", [False, True], ids=["passing test", "failing test"])
def test_the_finaliser_removes_the_row_once_the_run_ends(
    tmp_path: Path, probe_database: str, fail: bool
) -> None:
    """A committed row is gone after the process that wrote it has exited."""
    result = _run_probe(tmp_path, probe_database, fail=fail)

    assert result.returncode == (1 if fail else 0), result.stdout + result.stderr
    assert ("1 failed" if fail else "1 passed") in result.stdout
    assert _committed_rows(probe_database) == 0, (
        "the probe's row outlived the process that wrote it:\n" + result.stdout
    )


def test_the_check_notices_a_finaliser_that_does_not_clean_up(
    tmp_path: Path, probe_database: str
) -> None:
    """The negative case: with the finaliser disabled, the row must survive.

    Without this, the check above would pass even if the cleanup never ran —
    against a database that had nothing in it to begin with, "no rows left" is
    not evidence of anything.
    """
    result = _run_probe(tmp_path, probe_database, disable_cleanup=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _committed_rows(probe_database) == 1, (
        "the row was removed even though the finaliser was disabled, so the"
        " lifecycle check proves nothing:\n" + result.stdout
    )


# --- one run at a time, refused before the schema is touched --------------


def test_a_second_concurrent_run_is_refused_before_migrating(
    tmp_path: Path, probe_database: str, data_ownership
) -> None:
    """Holding the run lock makes the next run stop, and stop early.

    Early matters: the refusal has to happen before the migrations and before
    anything is emptied, or the second run would already have disturbed the
    first one's database by the time it noticed.
    """
    with psycopg.connect(probe_database, autocommit=True) as holder:
        with holder.cursor() as cursor:
            assert cursor.execute(
                "SELECT pg_try_advisory_lock(%s)", (data_ownership.run_lock_key,)
            ).fetchone()[0]

        result = _run_probe(tmp_path, probe_database)

        assert result.returncode != 0
        assert "another test run already holds this database" in (result.stdout + result.stderr)
        # Nothing was migrated: the refusal came first.
        with holder.cursor() as cursor:
            migrated = cursor.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
            ).fetchone()[0]
        assert migrated == 0, "the refused run created tables before it refused"

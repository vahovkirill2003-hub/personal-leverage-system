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
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
CONFTEST = ROOT / "tests" / "conftest.py"
TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the fixture ownership tests",
)

#: Prefix of the databases created for probe runs. Only a naming convention:
#: nothing is ever dropped by matching it, because a name is not evidence of who
#: created a database.
PROBE_PREFIX = "pls_probe_"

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
def new_probe_database() -> Callable[[], str]:
    """Hands out a fresh database per call, and drops exactly those afterwards.

    A unique name per probe environment, which is a different thing from the
    random ids this branch refused elsewhere: there the identifiers named test
    *data* and uniqueness would have hidden that nobody owned it, while here the
    name separates whole environments, and two probe runs that shared one
    database would genuinely be one environment.

    Nothing is dropped before creating. A `DROP DATABASE IF EXISTS` on a chosen
    name destroys whatever is sitting there, and this fixture has no way of
    knowing what that is. It creates, records what it created, and drops only
    that — never a database it merely found, and never a name matched by prefix.
    """
    created: list[str] = []

    def make() -> str:
        name = f"{PROBE_PREFIX}{uuid4().hex}"
        try:
            with psycopg.connect(_with_database("postgres"), autocommit=True) as admin:
                admin.execute(sql.SQL("CREATE DATABASE {name}").format(name=sql.Identifier(name)))
        except psycopg.errors.InsufficientPrivilege as error:
            # The one condition that is about the environment rather than the
            # code under test. Everything else — a duplicate name, a server that
            # is gone, a bad DSN — is a real failure and must be reported as one.
            pytest.skip(f"the test role may not CREATE DATABASE, so the probe cannot run: {error}")
        created.append(name)
        return _with_database(name)

    yield make

    for name in created:
        with psycopg.connect(_with_database("postgres"), autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {name} WITH (FORCE)").format(
                    name=sql.Identifier(name)
                )
            )


@pytest.fixture()
def probe_database(new_probe_database: Callable[[], str]) -> str:
    """One probe database, for the tests that need exactly one."""
    return new_probe_database()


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

    tmp_path.mkdir(parents=True, exist_ok=True)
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


# --- the probe fixture touches only what it created ------------------------


def test_two_probe_environments_get_databases_of_their_own(
    tmp_path: Path, new_probe_database: Callable[[], str]
) -> None:
    """Two probe runs must not share a database, or they are one environment.

    Both write the same row, with the same fixed id, through the same probe.
    Sharing a database would show up as a primary key violation in the second
    run — or, worse, as the first run's finaliser removing the second run's row.
    """
    first, second = new_probe_database(), new_probe_database()
    assert first != second

    first_result = _run_probe(tmp_path / "one", first, disable_cleanup=True)
    second_result = _run_probe(tmp_path / "two", second, disable_cleanup=True)

    assert first_result.returncode == 0, first_result.stdout + first_result.stderr
    assert second_result.returncode == 0, second_result.stdout + second_result.stderr
    assert _committed_rows(first) == 1
    assert _committed_rows(second) == 1


def test_a_database_carrying_the_old_fixed_name_is_left_alone(
    tmp_path: Path, new_probe_database: Callable[[], str]
) -> None:
    """The name a previous revision hard-coded is now just a name.

    That revision began by dropping `pls_fixture_lifecycle_probe`, so anything
    a developer happened to keep under that name was destroyed by running the
    suite. Nothing may drop a database this fixture did not create, and the
    check is made against a database standing exactly where the old code aimed.
    """
    bystander = "pls_fixture_lifecycle_probe"
    try:
        with psycopg.connect(_with_database("postgres"), autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {name}").format(name=sql.Identifier(bystander)))
    except psycopg.errors.DuplicateDatabase:
        # Somebody already keeps a database under this name — which is exactly
        # the situation the test is about. It is not this test's to open, to
        # write a sentinel into, or to drop afterwards, so there is nothing to
        # do but say so: creating the bystander is the only way to own it.
        pytest.skip(
            f"a database named {bystander!r} already exists;"
            " this test only inspects one it created itself"
        )
    except psycopg.errors.InsufficientPrivilege:
        pytest.skip(f"the test role may not CREATE DATABASE, so {bystander!r} cannot be set up")

    # Past this point the database exists because this test created it, which is
    # what makes writing the sentinel and dropping it afterwards permissible.
    try:
        with psycopg.connect(_with_database(bystander)) as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE sentinel (note text)")
                cursor.execute("INSERT INTO sentinel VALUES ('not the suite''s to delete')")
            connection.commit()

        probe = new_probe_database()
        assert f"/{bystander}" not in probe
        result = _run_probe(tmp_path, probe)
        assert result.returncode == 0, result.stdout + result.stderr

        with psycopg.connect(_with_database(bystander)) as connection:
            with connection.cursor() as cursor:
                assert cursor.execute("SELECT note FROM sentinel").fetchall() == [
                    ("not the suite's to delete",)
                ]
    finally:
        with psycopg.connect(_with_database("postgres"), autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {name} WITH (FORCE)").format(name=sql.Identifier(bystander))
            )


def test_only_a_missing_create_database_right_skips_the_probe(
    monkeypatch: pytest.MonkeyPatch, new_probe_database: Callable[[], str]
) -> None:
    """Every other failure is reported, not turned into a skipped test.

    A skip on `psycopg.Error` swallowed real breakage: a name that already
    exists, a server that is gone, a DSN that is wrong — all of them became a
    green run with one fewer test in it. Only the absence of the right to create
    a database is a statement about the environment rather than about the code.
    """

    def refuse(*args: object, **kwargs: object) -> None:
        raise psycopg.errors.DuplicateDatabase("database already exists")

    monkeypatch.setattr(psycopg, "connect", refuse)
    try:
        new_probe_database()
    except psycopg.errors.DuplicateDatabase:
        return
    except BaseException as raised:  # pytest's Skipped is a BaseException
        pytest.fail(
            "a duplicate database name was turned into"
            f" {type(raised).__name__}: {raised}."
            " A skip would make this very test disappear instead of failing,"
            " which is the behaviour it exists to rule out."
        )
    pytest.fail("the duplicate database name was not reported at all")

"""The cleanup the session fixture relies on, checked directly.

The fixture in `conftest.py` promises that a run removes its own rows when it
ends. That promise is what keeps a second run on the same database green, and it
is worth one test of its own: a suite that silently stopped cleaning up would
otherwise only show it on somebody's next run, as a unique-constraint violation
far from its cause.
"""

from __future__ import annotations

import psycopg

from pls.ids import uuid7


def test_the_run_can_empty_everything_it_writes(migrated_database, data_ownership) -> None:
    with psycopg.connect(migrated_database) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
                " VALUES (%s, 'INTAKE', 1, 'std', 'UTC')",
                (uuid7(),),
            )
        connection.commit()
        assert "case_record" in data_ownership.non_empty_tables(connection)

        data_ownership.remove_test_data(connection)
        assert data_ownership.non_empty_tables(connection) == ()


def test_the_schema_version_is_not_treated_as_test_data(migrated_database, data_ownership) -> None:
    """Truncating `alembic_version` would leave the database unversioned.

    The next run would then migrate from scratch over existing tables and fail on
    the first `CREATE TABLE`, so the exclusion is a property worth pinning.
    """
    with psycopg.connect(migrated_database) as connection:
        assert "alembic_version" not in data_ownership.domain_tables(connection)
        data_ownership.remove_test_data(connection)
        with connection.cursor() as cursor:
            assert cursor.execute("SELECT count(*) FROM alembic_version").fetchone()[0] == 1

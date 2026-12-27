"""Integrity comparisons whose SQL branches the monitor suite does not yet pin.

T18 already holds a case whose ledger version ran ahead of the projection. The
same check also has to notice a projection whose *state* disagrees at the same
version, and a case that never received the published revision it now has.
"""

from __future__ import annotations

import os
from uuid import UUID

import psycopg
import pytest

from pls.ids import is_uuid7, uuid7
from pls.observability.integrity_checks import (
    DivergenceCode,
    check_projection_against_ledger,
    check_revision_pointer,
)

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for PostgreSQL integrity tests",
)


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.close()


def _seed_intake(connection: psycopg.Connection) -> UUID:
    case_id = uuid7()
    event_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)
            VALUES (%s, 'INTAKE', 1, 'std', 'UTC')
            """,
            (case_id,),
        )
        cursor.execute(
            """
            INSERT INTO event (id, case_id, type, actor_type, occurred_at)
            VALUES (%s, %s, 'CASE_SUBMITTED', 'user', now())
            """,
            (event_id, case_id),
        )
        cursor.execute(
            """
            INSERT INTO state_transition
              (id, case_id, event_id, from_state, to_state, guard_results_ref,
               case_version_before, case_version_after)
            VALUES (%s, %s, %s, NULL, 'INTAKE', '[]', 0, 1)
            """,
            (uuid7(), case_id, event_id),
        )
    connection.commit()
    return case_id


def test_a_state_that_disagrees_with_the_ledger_is_reported_at_the_same_version(
    db: psycopg.Connection,
) -> None:
    """`14` §10.2 compares state *and* version. Matching versions are not enough.

    The row is inserted already divergent: an UPDATE would have to advance
    `case_version`, which would collapse this case into the version-lag T18
    already covers.
    """
    case_id = uuid7()
    event_id = uuid7()
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)
            VALUES (%s, 'CLARIFICATION', 1, 'std', 'UTC')
            """,
            (case_id,),
        )
        cursor.execute(
            """
            INSERT INTO event (id, case_id, type, actor_type, occurred_at)
            VALUES (%s, %s, 'CASE_SUBMITTED', 'user', now())
            """,
            (event_id, case_id),
        )
        cursor.execute(
            """
            INSERT INTO state_transition
              (id, case_id, event_id, from_state, to_state, guard_results_ref,
               case_version_before, case_version_after)
            VALUES (%s, %s, %s, NULL, 'INTAKE', '[]', 0, 1)
            """,
            (uuid7(), case_id, event_id),
        )
        found = check_projection_against_ledger(cursor, case_id)
    db.commit()

    assert len(found) == 1
    assert found[0].code is DivergenceCode.PROJECTION_VS_LEDGER
    assert found[0].case_id == case_id
    assert "CLARIFICATION@1" in found[0].detail
    assert "INTAKE@1" in found[0].detail


def test_an_unset_revision_pointer_is_reported_once_a_revision_is_published(
    db: psycopg.Connection,
) -> None:
    """`IS DISTINCT FROM` is what makes a NULL pointer a divergence rather than unknown."""
    case_id = _seed_intake(db)
    dossier_id, revision_id = uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
    with db.cursor() as cursor:
        cursor.execute("INSERT INTO dossier (id, case_id) VALUES (%s, %s)", (dossier_id, case_id))
        cursor.execute(
            """
            INSERT INTO dossier_revision
              (id, dossier_id, revision_number, content_hash, materiality, published_at)
            VALUES (%s, %s, 1, %s, 'material', now())
            """,
            (revision_id, dossier_id, content_hash),
        )
        found = check_revision_pointer(cursor, case_id)
    db.commit()

    assert len(found) == 1
    assert found[0].code is DivergenceCode.REVISION_POINTER
    assert "None" in found[0].detail
    assert str(revision_id) in found[0].detail


def test_a_pointer_at_the_published_revision_is_not_reported(db: psycopg.Connection) -> None:
    case_id = _seed_intake(db)
    dossier_id, revision_id = uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
    with db.cursor() as cursor:
        cursor.execute("INSERT INTO dossier (id, case_id) VALUES (%s, %s)", (dossier_id, case_id))
        cursor.execute(
            """
            INSERT INTO dossier_revision
              (id, dossier_id, revision_number, content_hash, materiality, published_at)
            VALUES (%s, %s, 1, %s, 'material', now())
            """,
            (revision_id, dossier_id, content_hash),
        )
        cursor.execute(
            "UPDATE case_record SET current_revision_id = %s, case_version = 2 WHERE id = %s",
            (revision_id, case_id),
        )
        found = check_revision_pointer(cursor, case_id)
    db.commit()
    assert found == []


def test_uuid7_requires_the_rfc_variant_bits() -> None:
    """The database predicate checks version *and* variant; the Python mirror must too."""
    generated = uuid7()
    assert is_uuid7(generated) is True

    raw = bytearray(generated.bytes)
    raw[8] = raw[8] & 0x3F  # clear the RFC 4122 variant bits
    assert is_uuid7(UUID(bytes=bytes(raw))) is False

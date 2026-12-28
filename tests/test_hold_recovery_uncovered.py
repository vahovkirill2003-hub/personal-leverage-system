"""Hold and recovery branches the TB-11 suite does not yet pin.

Recompute is the command that brings a stale projection up to the ledger. It
also has to restore the published revision pointer, and it has to refuse a
lost ledger rather than invent one. The other commands of the contour refuse
empty input and a missing artifact without writing.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
from uuid import UUID

import psycopg
import pytest

from pls.event_ledger import (
    EventRecord,
    StateTransitionRecord,
    append_event,
    append_state_transition,
)
from pls.ids import uuid7
from pls.state_machine import load_case_facts
from pls.state_machine.hold import (
    DivergenceCode,
    HoldRejected,
    LedgerBehindProjection,
    enter_diagnostic_hold,
    exit_diagnostic_hold,
    recompute_projection,
    reload_evidence_object,
)

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")
SEEDED_VERSION = 2

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for PostgreSQL hold tests",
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
            VALUES (%s, 'EXECUTION', %s, 'std', 'UTC')
            """,
            (case_id, SEEDED_VERSION),
        )
        genesis = append_event(
            cursor, EventRecord(type="CASE_SUBMITTED", actor_type="user", case_id=case_id)
        )
        append_state_transition(
            cursor,
            StateTransitionRecord(
                case_id=case_id,
                event_id=genesis,
                from_state=None,
                to_state="INTAKE",
                guard_results_ref="[]",
                case_version_before=0,
                case_version_after=1,
            ),
        )
        entry = append_event(
            cursor, EventRecord(type="SYNTHETIC_SEED", actor_type="system", case_id=case_id)
        )
        append_state_transition(
            cursor,
            StateTransitionRecord(
                case_id=case_id,
                event_id=entry,
                from_state="INTAKE",
                to_state="EXECUTION",
                guard_results_ref="[]",
                case_version_before=1,
                case_version_after=SEEDED_VERSION,
            ),
        )
    connection.commit()
    return case_id


def _publish_revision(
    connection: psycopg.Connection, case_id: UUID, *, revision_number: int, published: bool
) -> UUID:
    dossier_id, revision_id = uuid7(), uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO dossier (id, case_id) VALUES (%s, %s)
            ON CONFLICT (case_id) DO NOTHING
            """,
            (dossier_id, case_id),
        )
        cursor.execute("SELECT id FROM dossier WHERE case_id = %s", (case_id,))
        dossier_id = cursor.fetchone()[0]
        cursor.execute(
            """
            INSERT INTO dossier_revision
              (id, dossier_id, revision_number, content_hash, materiality, published_at)
            VALUES (%s, %s, %s, %s, 'material', CASE WHEN %s THEN now() ELSE NULL END)
            """,
            (
                revision_id,
                dossier_id,
                revision_number,
                f"{uuid7().hex}{uuid7().hex}",
                published,
            ),
        )
    connection.commit()
    return revision_id


def _ledger_ahead(connection: psycopg.Connection, case_id: UUID) -> None:
    with connection.cursor() as cursor:
        event_id = append_event(
            cursor, EventRecord(type="SYNTHETIC_LEDGER", actor_type="system", case_id=case_id)
        )
        append_state_transition(
            cursor,
            StateTransitionRecord(
                case_id=case_id,
                event_id=event_id,
                from_state="EXECUTION",
                to_state="EVIDENCE_COLLECTION",
                guard_results_ref="[]",
                case_version_before=SEEDED_VERSION,
                case_version_after=SEEDED_VERSION + 1,
            ),
        )
    connection.commit()


def test_recompute_restores_the_latest_published_revision_pointer(
    db: psycopg.Connection,
) -> None:
    """The projection's revision pointer is part of what recompute repairs.

    A later unpublished draft is not the current revision. Leaving the pointer
    unset, or pointing it at the draft, would make the monitor hold the case
    again as soon as the operator lifted the hold.
    """
    case_id = seed_case(db)
    published = _publish_revision(db, case_id, revision_number=1, published=True)
    _publish_revision(db, case_id, revision_number=2, published=False)
    _ledger_ahead(db, case_id)
    enter_diagnostic_hold(
        db,
        case_id,
        reason="projection behind ledger",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )

    recompute_projection(db, case_id, expected_case_version=SEEDED_VERSION)

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.current_state == "EVIDENCE_COLLECTION"
    assert facts.current_revision_id == published
    assert facts.diagnostic_hold is True


def test_recompute_refuses_a_case_whose_ledger_is_gone(db: psycopg.Connection) -> None:
    """No transitions means the projection cannot be derived (`17` §3.9)."""
    case_id = uuid7()
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)
            VALUES (%s, 'EXECUTION', 2, 'std', 'UTC')
            """,
            (case_id,),
        )
    db.commit()
    enter_diagnostic_hold(
        db,
        case_id,
        reason="ledger lost",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )

    with pytest.raises(LedgerBehindProjection, match="no transitions"):
        recompute_projection(db, case_id, expected_case_version=2)

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
        events = cursor.execute(
            "SELECT count(*) FROM event WHERE case_id = %s AND type = 'PROJECTION_RECOMPUTED'",
            (case_id,),
        ).fetchone()[0]
    assert facts.case_version == 2
    assert facts.current_state == "EXECUTION"
    assert events == 0


def test_reload_refuses_an_artifact_that_does_not_exist(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    enter_diagnostic_hold(db, case_id, reason="synthetic", actor_type="admin")
    missing = uuid7()

    with pytest.raises(HoldRejected, match="does not exist"):
        reload_evidence_object(
            db,
            case_id,
            missing,
            expected_case_version=SEEDED_VERSION,
            loader=lambda _: b"unused",
        )
    with db.cursor() as cursor:
        written = cursor.execute(
            "SELECT count(*) FROM event WHERE case_id = %s AND type = 'EVIDENCE_OBJECT_RELOADED'",
            (case_id,),
        ).fetchone()[0]
    assert written == 0


def test_exit_refuses_an_empty_resolution(db: psycopg.Connection) -> None:
    """The exit trace has to name the resolution; whitespace is not a name."""
    case_id = seed_case(db)
    enter_diagnostic_hold(db, case_id, reason="synthetic", actor_type="admin")

    with pytest.raises(HoldRejected, match="resolution must not be empty"):
        exit_diagnostic_hold(db, case_id, resolution="   ")

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.diagnostic_hold is True


def test_an_automatic_hold_cannot_carry_a_stale_reason_beside_the_locked_recheck(
    db: psycopg.Connection,
) -> None:
    """`reason_under_lock` supplies the reason; a second one would be the stale scan."""
    case_id = seed_case(db)
    with pytest.raises(HoldRejected, match="reason_under_lock supplies the reason"):
        enter_diagnostic_hold(
            db,
            case_id,
            reason="the unlocked scan",
            actor_type="system",
            divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
            reason_under_lock=lambda cursor, facts: None,
        )
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.diagnostic_hold is False

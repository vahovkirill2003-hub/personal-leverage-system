"""TB-11: diagnostic hold, the invariant monitor and the recovery contour.

Covers T18 (`22` §1) and the I10 part of T02 owed by this task (`PLS-071`),
plus the five regression cases `PLS-075` makes part of the decision itself.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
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
from pls.observability import invariant_monitor
from pls.observability.integrity_checks import (
    check_content_hashes,
    check_revision_pointer,
    scan,
)
from pls.state_machine import (
    DiagnosticHoldActive,
    TransitionCommand,
    VersionConflict,
    _apply_transition,
    load_case_facts,
)
from pls.state_machine.hold import (
    DivergenceCode,
    DivergenceUnresolved,
    HoldAlreadyActive,
    HoldNotActive,
    HoldRejected,
    LedgerBehindProjection,
    NothingCompensated,
    enter_diagnostic_hold,
    exit_diagnostic_hold,
    recompute_projection,
    register_defect,
    reload_evidence_object,
)

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for PostgreSQL hold tests",
)


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.close()


def seed_case(connection: psycopg.Connection, *, state: str = "EXECUTION", terminal: bool = False):
    """One synthetic case with a ledger that agrees with it.

    The creation protocol `17 v0.3` §3.7 шаг 4 writes the case row and its
    genesis transition in one commit, so a case without a ledger is a lost
    ledger rather than a case midway through creation — and the monitor now says
    so. A fixture that skipped the ledger would therefore describe a divergent
    case and would fail the exit gate for a reason unrelated to what it tests.

    The seeded ledger is genesis (0 -> 1, INTAKE) followed by one transition to
    the requested state, so every seeded case stands at version 2.
    """
    target = "CLOSED_COUNTED" if terminal else state
    assert target != "INTAKE", "seed_case builds a ledger that leaves INTAKE"
    case_id = uuid7()
    with connection.cursor() as cursor:
        if terminal:
            cursor.execute(
                """
                INSERT INTO case_record
                  (id, current_state, current_status, case_version, depth_level, timezone,
                   terminal_locked_at)
                VALUES (%s, %s, %s, 2, 'std', 'UTC', now())
                """,
                (case_id, target, target),
            )
        else:
            cursor.execute(
                """
                INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)
                VALUES (%s, %s, 2, 'std', 'UTC')
                """,
                (case_id, target),
            )
        genesis_event = append_event(
            cursor,
            EventRecord(type="CASE_SUBMITTED", actor_type="user", case_id=case_id),
        )
        append_state_transition(
            cursor,
            StateTransitionRecord(
                case_id=case_id,
                event_id=genesis_event,
                from_state=None,
                to_state="INTAKE",
                guard_results_ref="[]",
                case_version_before=0,
                case_version_after=1,
            ),
        )
        entry_event = append_event(
            cursor, EventRecord(type="SYNTHETIC_SEED", actor_type="system", case_id=case_id)
        )
        append_state_transition(
            cursor,
            StateTransitionRecord(
                case_id=case_id,
                event_id=entry_event,
                from_state="INTAKE",
                to_state=target,
                guard_results_ref="[]",
                case_version_before=1,
                case_version_after=2,
            ),
        )
    connection.commit()
    return case_id


SEEDED_VERSION = 2


def version_of(connection: psycopg.Connection, case_id: UUID) -> int:
    with connection.cursor() as cursor:
        return load_case_facts(cursor, case_id, lock=False).case_version


# --- PLS-075: the five regression cases -------------------------------------


def test_pls075_hold_only_update_of_a_non_terminal_case_keeps_the_version(
    db: psycopg.Connection,
) -> None:
    """Case 1: the projection is not advanced, so the version does not move."""
    case_id = seed_case(db)
    with db.cursor() as cursor:
        cursor.execute("UPDATE case_record SET diagnostic_hold = true WHERE id = %s", (case_id,))
    db.commit()
    assert version_of(db, case_id) == SEEDED_VERSION


def test_pls075_hold_only_update_of_a_terminal_case_keeps_the_version(
    db: psycopg.Connection,
) -> None:
    """Case 2: admitted by the rule, not by the terminal check being skipped."""
    case_id = seed_case(db, terminal=True)
    with db.cursor() as cursor:
        cursor.execute("UPDATE case_record SET diagnostic_hold = true WHERE id = %s", (case_id,))
    db.commit()
    assert version_of(db, case_id) == SEEDED_VERSION


def test_pls075_terminal_lock_still_refuses_a_state_change(db: psycopg.Connection) -> None:
    """Case 3: the hold exception did not open a hole in the terminal lock."""
    case_id = seed_case(db, terminal=True)
    with db.cursor() as cursor, pytest.raises(psycopg.Error):
        cursor.execute(
            "UPDATE case_record SET current_state = 'EXECUTION' WHERE id = %s", (case_id,)
        )
    db.rollback()


def test_pls075_ordinary_update_still_requires_a_greater_version(
    db: psycopg.Connection,
) -> None:
    """Case 4: monotonicity is untouched for everything that is an advance."""
    case_id = seed_case(db)
    with db.cursor() as cursor, pytest.raises(psycopg.Error):
        cursor.execute(
            "UPDATE case_record SET current_state = 'EVIDENCE_COLLECTION' WHERE id = %s",
            (case_id,),
        )
    db.rollback()


def test_pls075_hold_field_plus_a_foreign_field_is_not_the_exception(
    db: psycopg.Connection,
) -> None:
    """Case 5: the exception is narrow — one extra column and it does not apply.

    Both cases are checked: on a terminal case such an update is refused by the
    terminal lock, on a non-terminal one by the version rule. Neither is
    smuggled through as "a hold update that also happens to change something".
    """
    terminal = seed_case(db, terminal=True)
    with db.cursor() as cursor, pytest.raises(psycopg.Error):
        cursor.execute(
            "UPDATE case_record SET diagnostic_hold = true, current_state = 'EXECUTION'"
            " WHERE id = %s",
            (terminal,),
        )
    db.rollback()

    active = seed_case(db)
    with db.cursor() as cursor, pytest.raises(psycopg.Error):
        cursor.execute(
            "UPDATE case_record SET diagnostic_hold = true,"
            " current_state = 'EVIDENCE_COLLECTION' WHERE id = %s",
            (active,),
        )
    db.rollback()
    assert version_of(db, active) == SEEDED_VERSION


# --- hold lifecycle ---------------------------------------------------------


def test_entering_a_hold_requires_a_reason_and_records_its_event(
    db: psycopg.Connection,
) -> None:
    case_id = seed_case(db)
    with pytest.raises(HoldRejected):
        enter_diagnostic_hold(db, case_id, reason="   ", actor_type="admin")

    outcome = enter_diagnostic_hold(
        db,
        case_id,
        reason="projection EXECUTION@1 disagrees with ledger",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.diagnostic_hold is True
    assert facts.reason_event_id == outcome.event_id
    assert facts.case_version == SEEDED_VERSION, "a hold does not advance the projection"
    assert facts.current_status is None, "a hold creates no product status"

    with db.cursor() as cursor:
        stored = cursor.execute(
            "SELECT type, payload_ref FROM event WHERE id = %s", (outcome.event_id,)
        ).fetchone()
    assert stored[0] == "DIAGNOSTIC_HOLD_ENTERED"
    assert "PROJECTION_VS_LEDGER" in stored[1]


def test_an_automatic_hold_must_cite_a_divergence_code(db: psycopg.Connection) -> None:
    """An automatic actor may not invent a reason outside `14` §10.2."""
    case_id = seed_case(db)
    with pytest.raises(HoldRejected):
        enter_diagnostic_hold(db, case_id, reason="a feeling", actor_type="system")


def test_entry_and_exit_both_emit_informational_notifications(
    db: psycopg.Connection,
) -> None:
    """`17 v0.3` §5: both transitions of the hold notify, and never as decisions."""
    case_id = seed_case(db)
    entered = enter_diagnostic_hold(db, case_id, reason="synthetic", actor_type="admin")
    register_defect(
        db,
        case_id,
        expected_case_version=SEEDED_VERSION,
        defect_class="NOTE",
        criterion="synthetic",
        rationale="synthetic",
    )
    exited = exit_diagnostic_hold(db, case_id, resolution="synthetic resolution")

    with db.cursor() as cursor:
        kinds = cursor.execute(
            "SELECT kind FROM outbox WHERE case_id = %s ORDER BY created_tx_event_id",
            (case_id,),
        ).fetchall()
    assert [k for (k,) in kinds] == ["informational", "informational"]
    assert entered.notification_id != exited.notification_id

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.diagnostic_hold is False
    assert facts.reason_event_id is None
    assert facts.case_version == SEEDED_VERSION


def test_double_entry_and_exit_without_a_hold_are_refused(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    with pytest.raises(HoldNotActive):
        exit_diagnostic_hold(db, case_id, resolution="nothing to lift")
    enter_diagnostic_hold(db, case_id, reason="synthetic", actor_type="admin")
    with pytest.raises(HoldAlreadyActive):
        enter_diagnostic_hold(db, case_id, reason="synthetic again", actor_type="admin")


def test_a_hold_blocks_transitions_and_the_exit_releases_them(
    db: psycopg.Connection,
) -> None:
    case_id = seed_case(db)
    enter_diagnostic_hold(db, case_id, reason="synthetic", actor_type="admin")

    blocked = TransitionCommand(
        case_id=case_id,
        expected_case_version=SEEDED_VERSION,
        event_type="SYNTHETIC_TRANSITION",
        actor_type="system",
        to_state="EVIDENCE_COLLECTION",
    )
    with pytest.raises(DiagnosticHoldActive):
        _apply_transition(db, blocked)

    register_defect(
        db,
        case_id,
        expected_case_version=SEEDED_VERSION,
        defect_class="NOTE",
        criterion="synthetic",
        rationale="synthetic",
    )
    exit_diagnostic_hold(db, case_id, resolution="synthetic resolution")
    outcome = _apply_transition(db, blocked)
    assert outcome.case_version_after == SEEDED_VERSION + 1


# --- recovery contour (`17 v0.3` §3.9) --------------------------------------


def commit_transition(connection: psycopg.Connection, case_id: UUID, to_state: str, before: int):
    """Write a ledger transition without touching the projection.

    This is the shape a lost projection update leaves behind, and the only
    divergence class `PLS-073` admits repairing by command.
    """
    with connection.cursor() as cursor:
        event_id = append_event(
            cursor,
            EventRecord(type="SYNTHETIC_LEDGER", actor_type="system", case_id=case_id),
        )
        append_state_transition(
            cursor,
            StateTransitionRecord(
                case_id=case_id,
                event_id=event_id,
                from_state="EXECUTION",
                to_state=to_state,
                guard_results_ref="[]",
                case_version_before=before,
                case_version_after=before + 1,
            ),
        )
    connection.commit()


def test_recovery_commands_are_refused_outside_a_hold(db: psycopg.Connection) -> None:
    """`17 v0.3` §3.9 шаг 3: outside a hold there is nothing to compensate."""
    case_id = seed_case(db)
    commit_transition(db, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)
    with pytest.raises(HoldNotActive):
        recompute_projection(db, case_id, expected_case_version=SEEDED_VERSION)
    with pytest.raises(HoldNotActive):
        register_defect(
            db,
            case_id,
            expected_case_version=SEEDED_VERSION,
            defect_class="NOTE",
            criterion="synthetic",
            rationale="synthetic",
        )


def test_recompute_brings_the_projection_up_to_the_ledger(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    commit_transition(db, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)
    enter_diagnostic_hold(
        db,
        case_id,
        reason="projection behind ledger",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )

    with db.cursor() as cursor:
        ledger_before = cursor.execute(
            "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)
        ).fetchone()[0]

    outcome = recompute_projection(db, case_id, expected_case_version=SEEDED_VERSION)

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
        ledger = cursor.execute(
            "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)
        ).fetchone()[0]
        trace = cursor.execute(
            "SELECT type, causation_id FROM event WHERE id = %s", (outcome.event_id,)
        ).fetchone()
    assert facts.current_state == "EVIDENCE_COLLECTION"
    assert facts.case_version == SEEDED_VERSION + 1
    assert facts.diagnostic_hold is True, "recompute does not lift the hold"
    assert ledger == ledger_before, "the ledger is the source and is never written by recovery"
    assert trace[0] == "PROJECTION_RECOMPUTED"
    assert trace[1] is not None, "the trace points at the reason event"


def test_recompute_refuses_when_the_ledger_is_behind_the_projection(
    db: psycopg.Connection,
) -> None:
    """The other direction is a loss of ledger rows: restore `21` §3, not a command."""
    case_id = seed_case(db)
    enter_diagnostic_hold(
        db,
        case_id,
        reason="projection ahead of ledger",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )
    with pytest.raises(LedgerBehindProjection):
        recompute_projection(db, case_id, expected_case_version=SEEDED_VERSION)
    assert version_of(db, case_id) == SEEDED_VERSION


def test_register_defect_needs_no_gate_record(db: psycopg.Connection) -> None:
    """`PLS-073` п. 6 / `DMV-8`: a defect is no longer a side effect of a gate."""
    case_id = seed_case(db)
    enter_diagnostic_hold(db, case_id, reason="synthetic", actor_type="admin")
    defect_id = register_defect(
        db,
        case_id,
        expected_case_version=SEEDED_VERSION,
        defect_class="NOTE",
        criterion="synthetic-criterion",
        rationale="synthetic rationale",
    )
    with db.cursor() as cursor:
        source = cursor.execute(
            "SELECT source_gate_record_id FROM defect WHERE id = %s", (defect_id,)
        ).fetchone()
    assert source == (None,)


def test_reload_refuses_bytes_that_do_not_match_the_canonical_hash(
    db: psycopg.Connection,
) -> None:
    """A hash divergence is repaired by restoring the object, never by rewriting."""
    case_id = seed_case(db)
    artifact_id = uuid7()
    payload = b"synthetic-object-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO artifact
              (id, object_key, sha256, size, mime, quarantine_status, retention_class)
            VALUES (%s, %s, %s, %s, 'application/octet-stream', 'clean', 'synthetic')
            """,
            (artifact_id, f"synthetic/{artifact_id}", digest, len(payload)),
        )
    db.commit()
    enter_diagnostic_hold(db, case_id, reason="synthetic", actor_type="admin")

    outcome = reload_evidence_object(
        db, case_id, artifact_id, expected_case_version=SEEDED_VERSION, loader=lambda _: payload
    )
    assert outcome.content_hash == digest

    with pytest.raises(HoldRejected):
        reload_evidence_object(
            db,
            case_id,
            artifact_id,
            expected_case_version=SEEDED_VERSION,
            loader=lambda _: b"tampered",
        )

    with db.cursor() as cursor:
        stored = cursor.execute(
            "SELECT sha256 FROM artifact WHERE id = %s", (artifact_id,)
        ).fetchone()
    assert stored == (digest,), "the canonical hash is never rewritten"


# --- I10: a hold does not move time -----------------------------------------


def test_i10_a_hold_does_not_move_time(db: psycopg.Connection) -> None:
    """I10 (`17` §7, `PLS-071`): deadlines, timers and the ledger stand still.

    The hold window is expressed by placing the case's timeline in the past
    rather than by faking the database clock, which PostgreSQL offers no way to
    do: the experiment started ten days ago and two timers came due one and two
    days ago, so the hold is held across a window in which they are overdue.
    What the test asserts is byte equality of the snapshot before and after.
    """
    case_id = seed_case(db)
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO experiment_anchor
              (case_id, experiment_started_at, accepted_duration_days,
               planned_deadline_at, absolute_deadline_at)
            VALUES (%s, now() - interval '10 days', 14, now() - interval '3 days',
                    now() - interval '10 days' + interval '14 days')
            """,
            (case_id,),
        )
        for offset, kind in (("2 days", "SYNTHETIC_EARLY"), ("1 day", "SYNTHETIC_LATE")):
            cursor.execute(
                """
                INSERT INTO timer (id, case_id, kind, due_at, status, firing_idempotency_key)
                VALUES (%s, %s, %s, now() - (%s)::interval, 'armed', %s)
                """,
                (uuid7(), case_id, kind, offset, f"synthetic-{kind}-{case_id}"),
            )
        cursor.execute(
            """
            INSERT INTO preparation_interval
              (id, case_id, started_at, ended_at, job_or_run_id, stage_bucket)
            VALUES (%s, %s, now() - interval '9 days', now() - interval '9 days'
                    + interval '30 minutes', %s, 'synthetic')
            """,
            (uuid7(), case_id, uuid7()),
        )
    db.commit()

    def snapshot() -> tuple:
        with db.cursor() as cursor:
            deadline = cursor.execute(
                "SELECT absolute_deadline_at, planned_deadline_at FROM experiment_anchor"
                " WHERE case_id = %s",
                (case_id,),
            ).fetchone()
            timers = cursor.execute(
                "SELECT kind, due_at FROM timer WHERE case_id = %s ORDER BY due_at",
                (case_id,),
            ).fetchall()
            budget = cursor.execute(
                "SELECT consumed_minutes FROM preparation_budget WHERE case_id = %s",
                (case_id,),
            ).fetchone()
        return deadline, timers, budget

    before = snapshot()
    enter_diagnostic_hold(
        db,
        case_id,
        reason="held across a window in which two timers are overdue",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )
    during = snapshot()
    register_defect(
        db,
        case_id,
        expected_case_version=SEEDED_VERSION,
        defect_class="NOTE",
        criterion="synthetic",
        rationale="synthetic",
    )
    exit_diagnostic_hold(db, case_id, resolution="synthetic resolution")
    after = snapshot()

    assert before == during == after, "the hold moved time"
    assert version_of(db, case_id) == SEEDED_VERSION, "the hold advanced the projection"

    # Overdue timers accumulated during the hold are materialized as events
    # marked `held`, in `due_at` order rather than in the order they were
    # noticed. Two things are checked below, and a third deliberately is not.
    with db.cursor() as cursor:
        overdue = cursor.execute(
            "SELECT kind, due_at FROM timer WHERE case_id = %s AND due_at < now() ORDER BY due_at",
            (case_id,),
        ).fetchall()

    # 1. The selection contract: the query a processor must use returns the
    #    accumulated timers oldest-first, which is what `17` §5 requires of it.
    assert [kind for kind, _ in overdue] == ["SYNTHETIC_EARLY", "SYNTHETIC_LATE"]

    # 2. Read-back preserves the order the events were written in, when their
    #    timestamps differ. UUIDv7 orders by millisecond, so two events written
    #    inside one millisecond are separated only by their random tail;
    #    relying on that asserted the tie-break rather than any ordering, and
    #    is what made an earlier version of this fail on a faster runner. The
    #    timestamps below are set apart to remove that ambiguity. This
    #    establishes the read-back property alone — it says nothing about the
    #    times a real materializer would produce.
    with db.cursor() as cursor:
        for offset, (kind, _) in enumerate(overdue):
            append_event(
                cursor,
                EventRecord(
                    id=uuid7(timestamp_ms=1_800_000_000_000 + offset),
                    type="TIMER_FIRED",
                    actor_type="timer",
                    case_id=case_id,
                    payload_ref=f"held:{kind}",
                ),
            )
    db.commit()

    with db.cursor() as cursor:
        fired = cursor.execute(
            "SELECT payload_ref FROM event WHERE case_id = %s AND type = 'TIMER_FIRED' ORDER BY id",
            (case_id,),
        ).fetchall()
    assert [p for (p,) in fired] == ["held:SYNTHETIC_EARLY", "held:SYNTHETIC_LATE"]

    # 3. NOT checked here, and open until TB-29: that a running scheduler
    #    actually consumes the accumulated timers in this order after the exit.
    #    TB-11 has no scheduler to observe — durable timers, claims and the
    #    overdue scan belong to TB-29 — and asserting it against a loop written
    #    by this test would prove nothing about the system.


# --- T18: monitor finds the divergence, recovery clears it ------------------


def test_t18_monitor_detects_a_projection_divergence_and_holds_the_case(
    db: psycopg.Connection,
) -> None:
    case_id = seed_case(db)
    commit_transition(db, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)

    with db.cursor() as cursor:
        found = invariant_monitor.scan(cursor)
    # The scan is read-only, but it opened a transaction; `scan_and_hold` owns
    # its own commit boundary and refuses a connection with work in flight.
    db.rollback()
    mine = [d for d in found if d.case_id == case_id]
    assert len(mine) == 1
    assert mine[0].code is DivergenceCode.PROJECTION_VS_LEDGER

    held = [d for d in invariant_monitor.scan_and_hold(db) if d.case_id == case_id]
    assert len(held) == 1
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.diagnostic_hold is True
    assert facts.reason_event_id is not None
    assert facts.case_version == SEEDED_VERSION

    # `21` §4: repair by command, then exit, then the invariant check is clean.
    recompute_projection(db, case_id, expected_case_version=SEEDED_VERSION)
    exit_diagnostic_hold(db, case_id, resolution="projection recomputed from ledger")

    with db.cursor() as cursor:
        remaining = [d for d in invariant_monitor.scan(cursor) if d.case_id == case_id]
    assert remaining == []


def test_t18_an_already_held_case_is_not_held_twice(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    commit_transition(db, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)
    first = [d for d in invariant_monitor.scan_and_hold(db) if d.case_id == case_id]
    db.rollback()
    second = [d for d in invariant_monitor.scan_and_hold(db) if d.case_id == case_id]
    assert len(first) == 1
    assert second == [], "a held case is not re-reported while the operator works on it"


def test_the_counter_cache_check_is_declared_unimplemented(db: psycopg.Connection) -> None:
    """`PLS-074` п. 6: the fourth check of `14` §10.2 is owed by TB-08.

    It is named in the module rather than quietly absent, so nobody can read the
    monitor as covering all four comparisons.
    """
    assert invariant_monitor.UNIMPLEMENTED_CHECKS
    assert any("TB-08" in note for note in invariant_monitor.UNIMPLEMENTED_CHECKS)
    assert len(invariant_monitor.CHECKS) == 3


# --- review findings 2-4 -----------------------------------------------------


def test_recovery_commands_refuse_a_stale_expected_version(db: psycopg.Connection) -> None:
    """`17 v0.3` §3.9 шаг 2: the version is checked against the projection.

    The row lock serialises execution but says nothing about what the operator
    saw when they formed the command, so a stale version must be refused rather
    than reinterpreted — and refused without leaving any effect behind.
    """
    case_id = seed_case(db)
    commit_transition(db, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)
    enter_diagnostic_hold(
        db,
        case_id,
        reason="projection behind ledger",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )

    def effects() -> tuple[int, int]:
        with db.cursor() as cursor:
            events = cursor.execute(
                "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)
            ).fetchone()[0]
            defects = cursor.execute(
                "SELECT count(*) FROM defect WHERE case_id = %s", (case_id,)
            ).fetchone()[0]
        return events, defects

    artifact_id = uuid7()
    payload = b"synthetic-object-bytes-for-the-version-check"
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO artifact
              (id, object_key, sha256, size, mime, quarantine_status, retention_class)
            VALUES (%s, %s, %s, %s, 'application/octet-stream', 'clean', 'synthetic')
            """,
            (
                artifact_id,
                f"synthetic/{artifact_id}",
                hashlib.sha256(payload).hexdigest(),
                len(payload),
            ),
        )
    db.commit()

    before = effects()
    for call in (
        lambda: recompute_projection(db, case_id, expected_case_version=99),
        lambda: register_defect(
            db,
            case_id,
            expected_case_version=99,
            defect_class="NOTE",
            criterion="synthetic",
            rationale="synthetic",
        ),
        lambda: reload_evidence_object(
            db, case_id, artifact_id, expected_case_version=99, loader=lambda _: payload
        ),
    ):
        with pytest.raises(VersionConflict):
            call()
    assert effects() == before, "a refused command left an effect behind"
    assert version_of(db, case_id) == SEEDED_VERSION


def test_exit_refuses_while_the_divergence_still_stands(db: psycopg.Connection) -> None:
    """`17 v0.3` §5: a compensating event is not proof that anything was fixed.

    `RegisterDefect` records a cause and repairs nothing, so a hold entered for
    a projection divergence cannot be lifted after it alone.
    """
    case_id = seed_case(db)
    commit_transition(db, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)
    enter_diagnostic_hold(
        db,
        case_id,
        reason="projection behind ledger",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )
    register_defect(
        db,
        case_id,
        expected_case_version=SEEDED_VERSION,
        defect_class="NOTE",
        criterion="synthetic",
        rationale="cause recorded, nothing repaired",
    )

    with pytest.raises(DivergenceUnresolved):
        exit_diagnostic_hold(db, case_id, resolution="premature")

    with db.cursor() as cursor:
        assert load_case_facts(cursor, case_id, lock=False).diagnostic_hold is True

    recompute_projection(db, case_id, expected_case_version=SEEDED_VERSION)
    exit_diagnostic_hold(db, case_id, resolution="projection recomputed")
    with db.cursor() as cursor:
        assert load_case_facts(cursor, case_id, lock=False).diagnostic_hold is False


def test_exit_refuses_when_this_episode_compensated_nothing(db: psycopg.Connection) -> None:
    """§5 requires the trace to name what was corrected and by which event."""
    case_id = seed_case(db)
    enter_diagnostic_hold(db, case_id, reason="synthetic", actor_type="admin")
    with pytest.raises(NothingCompensated):
        exit_diagnostic_hold(db, case_id, resolution="nothing was done")


def test_an_event_from_a_previous_hold_does_not_open_this_one(
    db: psycopg.Connection,
) -> None:
    """Episode membership is causal, not chronological.

    A recovery command from an earlier, already-lifted hold must not satisfy the
    exit gate of a later one.
    """
    case_id = seed_case(db)
    enter_diagnostic_hold(db, case_id, reason="first episode", actor_type="admin")
    register_defect(
        db,
        case_id,
        expected_case_version=SEEDED_VERSION,
        defect_class="NOTE",
        criterion="synthetic",
        rationale="first episode",
    )
    exit_diagnostic_hold(db, case_id, resolution="first episode closed")

    enter_diagnostic_hold(db, case_id, reason="second episode", actor_type="admin")
    with pytest.raises(NothingCompensated):
        exit_diagnostic_hold(db, case_id, resolution="reusing the previous episode's work")


def test_the_exit_trace_names_the_correcting_event(db: psycopg.Connection) -> None:
    """§5: "в trace — что исправлено и каким событием" — an id, not prose."""
    case_id = seed_case(db)
    commit_transition(db, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)
    enter_diagnostic_hold(
        db,
        case_id,
        reason="projection behind ledger",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )
    recomputed = recompute_projection(db, case_id, expected_case_version=SEEDED_VERSION)
    exited = exit_diagnostic_hold(db, case_id, resolution="projection recomputed")

    with db.cursor() as cursor:
        causation, payload = cursor.execute(
            "SELECT causation_id, payload_ref FROM event WHERE id = %s", (exited.event_id,)
        ).fetchone()
    assert causation == recomputed.event_id
    assert str(recomputed.event_id) in payload


def test_scan_and_hold_commits_the_hold_for_other_connections(
    migrated_database: str,
) -> None:
    """The monitor's hold must exist outside its own session, or it holds nothing.

    Read back on a second connection, and after the monitor's own connection is
    closed: an uncommitted hold is invisible to every other process and is rolled
    back on close, which would make the monitor appear to work while protecting
    nothing.
    """
    monitor = psycopg.connect(migrated_database)
    case_id = seed_case(monitor)
    commit_transition(monitor, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)

    held = [d for d in invariant_monitor.scan_and_hold(monitor) if d.case_id == case_id]
    assert len(held) == 1
    monitor.close()

    observer = psycopg.connect(migrated_database)
    try:
        with observer.cursor() as cursor:
            facts = load_case_facts(cursor, case_id, lock=False)
            events = cursor.execute(
                "SELECT count(*) FROM event"
                " WHERE case_id = %s AND type = 'DIAGNOSTIC_HOLD_ENTERED'",
                (case_id,),
            ).fetchone()[0]
        assert facts.diagnostic_hold is True
        assert facts.reason_event_id is not None
        assert events == 1
    finally:
        observer.close()


def test_scan_and_hold_refuses_a_connection_with_work_in_flight(
    db: psycopg.Connection,
) -> None:
    """The commit boundary is a contract, checked rather than assumed.

    Committing per hold on a connection whose caller has work open would either
    commit that work or lose the holds; neither is guessed at.
    """
    with db.cursor() as cursor:
        cursor.execute("SELECT 1")
    with pytest.raises(invariant_monitor.MonitorConnectionMisuse):
        invariant_monitor.scan_and_hold(db)
    db.rollback()


def test_a_case_repaired_between_scan_and_hold_is_not_held(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The divergence is re-established under the row lock (review finding 4).

    The repair has to land *between* the monitor's unlocked scan and its write,
    which is the only window the re-check exists for. Repairing before the call
    would leave the primary scan with nothing to report, and the test would pass
    with the re-check deleted.

    So the repair is committed from inside the primary scan, by wrapping the
    function `scan_and_hold` uses for it.

    The re-check under the lock goes through the same wrapper — `current_divergence`
    lives in `invariant_monitor` and resolves `scan` from its module globals, so
    patching that name reaches both calls. What keeps the re-check honest is the
    wrapper itself: it delegates to `real_scan` every time and performs the
    intervention once, so the second call reports the repaired state exactly as
    the unpatched function would. (`hold` imports `scan` separately, but that
    copy serves the exit gate, not this precondition.)
    """
    monitor = psycopg.connect(migrated_database)
    worker = psycopg.connect(migrated_database)
    try:
        case_id = seed_case(monitor)
        commit_transition(monitor, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)

        real_scan = invariant_monitor.scan
        repaired: list[bool] = []

        def scan_then_repair(cursor, scoped_case_id=None):
            found = real_scan(cursor, scoped_case_id)
            if not repaired:
                with worker.cursor() as worker_cursor:
                    worker_cursor.execute(
                        "UPDATE case_record SET current_state = 'EVIDENCE_COLLECTION',"
                        " case_version = %s WHERE id = %s",
                        (SEEDED_VERSION + 1, case_id),
                    )
                worker.commit()
                repaired.append(True)
            return found

        monkeypatch.setattr(invariant_monitor, "scan", scan_then_repair)
        held = [d for d in invariant_monitor.scan_and_hold(monitor) if d.case_id == case_id]

        assert repaired, "the repair never ran; the test proves nothing"
        assert held == [], "a healthy case was held on a stale reading"
        with worker.cursor() as cursor:
            assert load_case_facts(cursor, case_id, lock=False).diagnostic_hold is False
    finally:
        monitor.close()
        worker.close()


def test_the_recorded_reason_comes_from_the_locked_recheck(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold that is right to exist must also be right about why.

    The case diverges one way when the monitor first looks and another way by
    the time it writes. The hold is warranted either way — what must not happen
    is a record citing the divergence that was already gone.
    """
    monitor = psycopg.connect(migrated_database)
    worker = psycopg.connect(migrated_database)
    try:
        case_id = seed_case(monitor)
        commit_transition(monitor, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)

        real_scan = invariant_monitor.scan
        swapped: list[str] = []

        def scan_then_swap_the_divergence(cursor, scoped_case_id=None):
            found = real_scan(cursor, scoped_case_id)
            if not swapped:
                # Repair the version disagreement and introduce a different one:
                # the projection now agrees with the ledger but points at no
                # published revision while one exists.
                with worker.cursor() as worker_cursor:
                    worker_cursor.execute(
                        "UPDATE case_record SET current_state = 'EVIDENCE_COLLECTION',"
                        " case_version = %s WHERE id = %s",
                        (SEEDED_VERSION + 1, case_id),
                    )
                    dossier_id, revision_id = uuid7(), uuid7()
                    worker_cursor.execute(
                        "INSERT INTO dossier (id, case_id) VALUES (%s, %s)",
                        (dossier_id, case_id),
                    )
                    worker_cursor.execute(
                        """
                        INSERT INTO dossier_revision
                          (id, dossier_id, revision_number, content_hash, materiality,
                           published_at)
                        VALUES (%s, %s, 1, %s, 'material', now())
                        """,
                        (revision_id, dossier_id, "a" * 64),
                    )
                worker.commit()
                swapped.append(found[0].detail if found else "")
            return found

        monkeypatch.setattr(invariant_monitor, "scan", scan_then_swap_the_divergence)
        held = [d for d in invariant_monitor.scan_and_hold(monitor) if d.case_id == case_id]

        assert swapped, "the swap never ran; the test proves nothing"
        assert len(held) == 1
        assert held[0].code is DivergenceCode.REVISION_POINTER, (
            "the monitor returned the divergence it first saw, not the one it recorded"
        )
    finally:
        monitor.close()
        worker.close()

    observer = psycopg.connect(migrated_database)
    try:
        with observer.cursor() as cursor:
            facts = load_case_facts(cursor, case_id, lock=False)
            payload = cursor.execute(
                "SELECT payload_ref FROM event WHERE id = %s", (facts.reason_event_id,)
            ).fetchone()[0]
        assert payload.startswith("REVISION_POINTER"), (
            f"the hold event cites a stale divergence: {payload}"
        )
        assert "disagrees with ledger" not in payload
    finally:
        observer.close()


def test_recompute_restores_a_terminal_case_consistently(db: psycopg.Connection) -> None:
    """The terminal branch of `recompute_projection`, uncovered until now.

    Four things at once, because they only mean something together: the lock is
    taken, state and version agree with the ledger, the hold survives until an
    explicit exit, and the restored terminal case refuses every change outside
    the diagnostic exception.
    """
    case_id = seed_case(db)
    with db.cursor() as cursor:
        event_id = append_event(
            cursor,
            EventRecord(type="SYNTHETIC_LEDGER", actor_type="system", case_id=case_id),
        )
        append_state_transition(
            cursor,
            StateTransitionRecord(
                case_id=case_id,
                event_id=event_id,
                from_state="EXECUTION",
                to_state="CLOSED_COUNTED",
                guard_results_ref="[]",
                case_version_before=SEEDED_VERSION,
                case_version_after=SEEDED_VERSION + 1,
            ),
        )
    db.commit()

    enter_diagnostic_hold(
        db,
        case_id,
        reason="projection behind a terminal ledger",
        divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
    )
    recompute_projection(db, case_id, expected_case_version=SEEDED_VERSION)

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.current_state == "CLOSED_COUNTED"
    assert facts.current_status == "CLOSED_COUNTED"
    assert facts.case_version == SEEDED_VERSION + 1, "the version agrees with the ledger"
    assert facts.terminal_locked_at is not None, "the terminal lock is taken"
    assert facts.diagnostic_hold is True, "the hold survives the repair"

    # The restored terminal case refuses everything but the diagnostic fields.
    with db.cursor() as cursor, pytest.raises(psycopg.Error):
        cursor.execute(
            "UPDATE case_record SET current_state = 'EXECUTION' WHERE id = %s", (case_id,)
        )
    db.rollback()
    with db.cursor() as cursor, pytest.raises(psycopg.Error):
        cursor.execute("UPDATE case_record SET terminal_locked_at = NULL WHERE id = %s", (case_id,))
    db.rollback()

    exit_diagnostic_hold(db, case_id, resolution="terminal projection recomputed")
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.diagnostic_hold is False
    assert facts.case_version == SEEDED_VERSION + 1, (
        "the exit did not advance the projection either"
    )


# --- PLS-076: the monitor raises its own notification, and nothing else ------


def monitor_connection(dsn: str) -> psycopg.Connection:
    """A connection acting as `pls_monitor`, as the scheduler process would."""
    connection = psycopg.connect(dsn)
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE pls_monitor")
    connection.commit()
    return connection


def test_pls076_scan_and_hold_under_the_monitor_role_is_visible_elsewhere(
    migrated_database: str,
) -> None:
    """The whole entry runs under the role that will run it in production.

    Earlier tests exercised the monitor's privileges statement by statement and
    the entry itself as a superuser, which is exactly how the outbox write went
    unnoticed: no single statement was wrong, and the combination was never run
    under the role that has to perform it. Read back on a second connection,
    after the monitor's own is closed, so nothing uncommitted can be mistaken
    for a hold.
    """
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    commit_transition(setup, case_id, "EVIDENCE_COLLECTION", SEEDED_VERSION)
    setup.close()

    monitor = monitor_connection(migrated_database)
    try:
        held = [d for d in invariant_monitor.scan_and_hold(monitor) if d.case_id == case_id]
        assert len(held) == 1
    finally:
        monitor.close()

    observer = psycopg.connect(migrated_database)
    try:
        with observer.cursor() as cursor:
            facts = load_case_facts(cursor, case_id, lock=False)
            event_type = cursor.execute(
                "SELECT type FROM event WHERE id = %s", (facts.reason_event_id,)
            ).fetchone()
            kind, created_by = cursor.execute(
                "SELECT kind, created_tx_event_id FROM outbox WHERE case_id = %s", (case_id,)
            ).fetchone()
        assert facts.diagnostic_hold is True
        assert event_type == ("DIAGNOSTIC_HOLD_ENTERED",)
        assert kind == "informational"
        assert created_by == facts.reason_event_id, "the notification names its own hold event"
    finally:
        observer.close()


def test_pls076_a_decision_notification_from_the_monitor_is_refused(
    migrated_database: str,
) -> None:
    """`PLS-076`: the monitor may raise the alarm, not ask Кирилл to decide."""
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    setup.close()

    monitor = monitor_connection(migrated_database)
    try:
        with monitor.cursor() as cursor:
            event_id = append_event(
                cursor,
                EventRecord(type="DIAGNOSTIC_HOLD_ENTERED", actor_type="system", case_id=case_id),
            )
            with pytest.raises(psycopg.Error):
                cursor.execute(
                    """
                    INSERT INTO outbox
                      (id, logical_notification_id, case_id, kind, payload_ref,
                       created_tx_event_id)
                    VALUES (%s, %s, %s, 'decision', 'synthetic', %s)
                    """,
                    (uuid7(), f"synthetic-decision-{case_id}", case_id, event_id),
                )
        monitor.rollback()
    finally:
        monitor.close()


def test_pls076_a_notification_on_a_foreign_event_is_refused(
    migrated_database: str,
) -> None:
    """The notification must name a hold event of its own case.

    Two ways to get that wrong are checked: an event belonging to another case,
    and an event of this case that is not a hold event at all.
    """
    setup = psycopg.connect(migrated_database)
    mine = seed_case(setup)
    other = seed_case(setup)
    with setup.cursor() as cursor:
        foreign_event = append_event(
            cursor,
            EventRecord(type="DIAGNOSTIC_HOLD_ENTERED", actor_type="system", case_id=other),
        )
        unrelated_event = append_event(
            cursor, EventRecord(type="SYNTHETIC_OTHER", actor_type="system", case_id=mine)
        )
    setup.commit()
    setup.close()

    monitor = monitor_connection(migrated_database)
    try:
        for label, event_id in (("foreign case", foreign_event), ("not a hold", unrelated_event)):
            with monitor.cursor() as cursor, pytest.raises(psycopg.Error):
                cursor.execute(
                    """
                    INSERT INTO outbox
                      (id, logical_notification_id, case_id, kind, payload_ref,
                       created_tx_event_id)
                    VALUES (%s, %s, %s, 'informational', 'synthetic', %s)
                    """,
                    (uuid7(), f"synthetic-{label}-{mine}", mine, event_id),
                )
            monitor.rollback()
    finally:
        monitor.close()


def test_pls076_a_refused_notification_rolls_back_the_whole_hold(
    migrated_database: str,
) -> None:
    """`14` §3.3 makes event and notification one transaction; so is the failure.

    The failure is provoked inside the real `EnterDiagnosticHold`, not in
    hand-written SQL followed by an explicit rollback: that would only prove
    that a rollback rolls back. The monitor's outbox privilege is withdrawn for
    the duration, so the notification fails where the command writes it, and
    what is asserted is that the command left nothing behind — no hold, and no
    hold event — read on a separate connection.
    """
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    with setup.cursor() as cursor:
        events_before = cursor.execute(
            "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)
        ).fetchone()[0]
        cursor.execute("REVOKE INSERT ON TABLE outbox FROM pls_monitor")
    setup.commit()

    try:
        monitor = monitor_connection(migrated_database)
        try:
            with pytest.raises(psycopg.Error):
                enter_diagnostic_hold(
                    monitor,
                    case_id,
                    reason="synthetic divergence",
                    actor_type="system",
                    actor_id="invariant-monitor",
                    divergence_code=DivergenceCode.PROJECTION_VS_LEDGER,
                )
        finally:
            monitor.close()
    finally:
        with setup.cursor() as cursor:
            cursor.execute(
                "GRANT INSERT (id, logical_notification_id, case_id, kind, payload_ref,"
                " created_tx_event_id) ON TABLE outbox TO pls_monitor"
            )
        setup.commit()
        setup.close()

    observer = psycopg.connect(migrated_database)
    try:
        with observer.cursor() as cursor:
            facts = load_case_facts(cursor, case_id, lock=False)
            events = cursor.execute(
                "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)
            ).fetchone()[0]
            notifications = cursor.execute(
                "SELECT count(*) FROM outbox WHERE case_id = %s", (case_id,)
            ).fetchone()[0]
        assert facts.diagnostic_hold is False, "a hold survived its refused notification"
        assert facts.reason_event_id is None
        assert events == events_before, "the hold event survived its refused notification"
        assert notifications == 0
    finally:
        observer.close()


def test_pls076_the_monitor_still_cannot_touch_delivery_or_existing_rows(
    db: psycopg.Connection,
) -> None:
    """The privilege is narrowed by column as well as by row."""
    for column in ("status", "attempts", "delivered_at", "telegram_message_id"):
        assert db.execute(
            "SELECT has_column_privilege('pls_monitor', 'outbox', %s, 'INSERT')", (column,)
        ).fetchone() == (False,), f"the monitor must not set {column} on creation"
    for privilege in ("UPDATE", "DELETE"):
        assert db.execute(
            "SELECT has_table_privilege('pls_monitor', 'outbox', %s)", (privilege,)
        ).fetchone() == (False,), f"the monitor must hold no {privilege} on outbox"


# --- review finding 1: a lost ledger is a divergence, not an exemption ------


def seed_case_without_ledger(connection: psycopg.Connection) -> UUID:
    """A stored case with no transitions at all — the shape of a lost ledger.

    `17 v0.3` §3.7 шаг 4 writes the case row and its genesis transition in one
    commit, so this state cannot arise from an unfinished creation. It arises
    from losing the ledger, which is exactly what the monitor must catch.
    """
    case_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)
            VALUES (%s, 'EXECUTION', 2, 'std', 'UTC')
            """,
            (case_id,),
        )
    connection.commit()
    return case_id


def test_a_case_without_any_ledger_is_reported_as_diverging(
    db: psycopg.Connection,
) -> None:
    """An inner join used to drop such a case, and the monitor never saw it."""
    case_id = seed_case_without_ledger(db)
    with db.cursor() as cursor:
        found = [d for d in invariant_monitor.scan(cursor) if d.case_id == case_id]
    db.rollback()
    assert len(found) == 1
    assert found[0].code is DivergenceCode.PROJECTION_VS_LEDGER
    assert "no ledger transitions" in found[0].detail


def _seed_published_revision(
    connection: psycopg.Connection, case_id: UUID, *, revision_number: int = 1
) -> tuple[UUID, UUID, str]:
    dossier_id, revision_id = uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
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
            VALUES (%s, %s, %s, %s, 'material', now())
            """,
            (revision_id, dossier_id, revision_number, content_hash),
        )
    connection.commit()
    return dossier_id, revision_id, content_hash


def test_the_revision_pointer_ignores_a_later_unpublished_revision(
    db: psycopg.Connection,
) -> None:
    """`14` §10.2 compares against the latest *published* revision.

    A draft numbered above the published one is not yet the case's current
    revision. Treating it as such would hold a healthy case.
    """
    case_id = seed_case(db)
    dossier_id, published_id, _ = _seed_published_revision(db, case_id)
    with db.cursor() as cursor:
        cursor.execute(
            "UPDATE case_record SET current_revision_id = %s, case_version = 3 WHERE id = %s",
            (published_id, case_id),
        )
        cursor.execute(
            """
            INSERT INTO dossier_revision
              (id, dossier_id, revision_number, content_hash, materiality, published_at)
            VALUES (%s, %s, 2, %s, 'material', NULL)
            """,
            (uuid7(), dossier_id, f"{uuid7().hex}{uuid7().hex}"),
        )
        found = check_revision_pointer(cursor, case_id)
    db.commit()
    assert found == []


def test_the_revision_pointer_reports_a_case_left_on_an_older_publication(
    db: psycopg.Connection,
) -> None:
    case_id = seed_case(db)
    _, first_id, _ = _seed_published_revision(db, case_id)
    _, latest_id, _ = _seed_published_revision(db, case_id, revision_number=2)
    with db.cursor() as cursor:
        cursor.execute(
            "UPDATE case_record SET current_revision_id = %s, case_version = 3 WHERE id = %s",
            (first_id, case_id),
        )
        found = check_revision_pointer(cursor, case_id)
    db.commit()
    assert len(found) == 1
    assert found[0].code is DivergenceCode.REVISION_POINTER
    assert str(latest_id) in found[0].detail
    assert found[0].case_id == case_id


def test_a_gate_hash_that_diverges_from_its_revision_is_reported(
    db: psycopg.Connection,
) -> None:
    """The hash check is the remaining defence if the revision-hash FK ever fails.

    Under the migrated schema the foreign key refuses the mismatch, so the test
    drops that constraint inside a transaction and rolls the DDL back afterwards.
    """
    case_id = seed_case(db)
    _, revision_id, revision_hash = _seed_published_revision(db, case_id)
    attempt_id, record_id = uuid7(), uuid7()
    foreign_hash = "b" * 64
    assert foreign_hash != revision_hash

    try:
        with db.cursor() as cursor:
            cursor.execute("ALTER TABLE gate_record DROP CONSTRAINT fk_gate_record_revision_hash")
            cursor.execute(
                """
                INSERT INTO gate_attempt
                  (id, case_id, gate_type, mode, revision_id, content_hash,
                   criteria_version, status)
                VALUES (%s, %s, 'TR', 'INITIAL', %s, %s, 'synthetic-v1', 'completed')
                """,
                (attempt_id, case_id, revision_id, revision_hash),
            )
            cursor.execute(
                """
                INSERT INTO gate_record
                  (id, gate_attempt_id, gate_type, mode, case_id, revision_id, content_hash,
                   result, criteria_version)
                VALUES (%s, %s, 'TR', 'INITIAL', %s, %s, %s,
                        'TECH_REVIEW_RETURNED', 'synthetic-v1')
                """,
                (record_id, attempt_id, case_id, revision_id, foreign_hash),
            )
            found = check_content_hashes(cursor, case_id)
        assert len(found) == 1
        assert found[0].code is DivergenceCode.CONTENT_HASH
        assert str(record_id) in found[0].detail
    finally:
        db.rollback()
        with db.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1 FROM pg_constraint
                WHERE conname = 'fk_gate_record_revision_hash'
                """
            )
            assert cursor.fetchone() == (1,), "the revision-hash FK must be restored"


def test_a_matching_gate_hash_is_not_reported(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    _, revision_id, content_hash = _seed_published_revision(db, case_id)
    attempt_id = uuid7()
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO gate_attempt
              (id, case_id, gate_type, mode, revision_id, content_hash,
               criteria_version, status)
            VALUES (%s, %s, 'TR', 'INITIAL', %s, %s, 'synthetic-v1', 'completed')
            """,
            (attempt_id, case_id, revision_id, content_hash),
        )
        cursor.execute(
            """
            INSERT INTO gate_record
              (id, gate_attempt_id, gate_type, mode, case_id, revision_id, content_hash,
               result, criteria_version)
            VALUES (%s, %s, 'TR', 'INITIAL', %s, %s, %s,
                    'TECH_REVIEW_PASSED', 'synthetic-v1')
            """,
            (uuid7(), attempt_id, case_id, revision_id, content_hash),
        )
        found = check_content_hashes(cursor, case_id)
    db.commit()
    assert found == []


def test_a_scoped_scan_does_not_report_another_cases_divergence(
    db: psycopg.Connection,
) -> None:
    """Hold commands re-check exactly the case they hold (`14` §10.2)."""
    healthy = seed_case(db)
    diverging = seed_case_without_ledger(db)
    with db.cursor() as cursor:
        scoped_healthy = scan(cursor, healthy)
        scoped_diverging = scan(cursor, diverging)
    db.rollback()
    assert scoped_healthy == []
    assert len(scoped_diverging) == 1
    assert scoped_diverging[0].case_id == diverging
    assert scoped_diverging[0].code is DivergenceCode.PROJECTION_VS_LEDGER


def test_a_lost_ledger_cannot_be_cleared_by_registering_a_defect(
    db: psycopg.Connection,
) -> None:
    """The consequence the dropped row hid: a hold liftable by doing nothing.

    While the check silently passed such a case, the exit gate — which re-runs
    exactly that check — also passed it, so `RegisterDefect` alone satisfied
    both gates and unblocked a case whose ledger was gone. Now the exit refuses,
    and the recovery command refuses too: a lost ledger is restore `21` §3, not
    something a compensating command can rebuild.
    """
    case_id = seed_case_without_ledger(db)
    held = [d for d in invariant_monitor.scan_and_hold(db) if d.case_id == case_id]
    assert len(held) == 1

    register_defect(
        db,
        case_id,
        expected_case_version=2,
        defect_class="NOTE",
        criterion="synthetic",
        rationale="cause recorded, ledger still gone",
    )
    with pytest.raises(DivergenceUnresolved):
        exit_diagnostic_hold(db, case_id, resolution="premature")

    with pytest.raises(LedgerBehindProjection):
        recompute_projection(db, case_id, expected_case_version=2)

    with db.cursor() as cursor:
        assert load_case_facts(cursor, case_id, lock=False).diagnostic_hold is True

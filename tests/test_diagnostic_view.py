"""TB-34: the read-only diagnostic view (architecture §13.4).

Acceptance shows three things: the operator sees the reason for the current
hold, the divergences and the recovery events of this episode; viewing changes
nothing; and the write refusal is a property of the view rather than of the
role, proved under a role that *does* hold write privileges.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from pls.event_ledger import (
    EventRecord,
    StateTransitionRecord,
    append_event,
    append_state_transition,
)
from pls.ids import uuid7
from pls.observability import diagnostic_view, invariant_monitor
from pls.observability.diagnostic_view import (
    CaseDiagnostic,
    CaseNotFound,
    read_case,
    render,
)
from pls.state_machine import load_case_facts
from pls.state_machine.hold import (
    DivergenceCode,
    enter_diagnostic_hold,
    register_defect,
)

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the diagnostic view tests",
)


@pytest.fixture(scope="module")
def migrated_database() -> str:
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    try:
        config = Config(ROOT / "alembic.ini")
        command.upgrade(config, "head")
        yield TEST_DATABASE_URL
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.close()


def operator_connection(dsn: str) -> psycopg.Connection:
    """A connection acting as `pls_monitor` — the target role for this view.

    It is the role with the broadest read access in the matrix, which the view
    needs, and it holds two write privileges (`PLS-074`, `PLS-076`). That second
    property is why it is the right role to prove read-only under: a role that
    could not write anyway would prove nothing about the view.
    """
    connection = psycopg.connect(dsn)
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE pls_monitor")
    connection.commit()
    return connection


def seed_case(connection: psycopg.Connection, *, state: str = "EXECUTION") -> UUID:
    """A case whose ledger agrees with it (`17 v0.3` §3.7): genesis, then one step."""
    case_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)
            VALUES (%s, %s, 2, 'std', 'UTC')
            """,
            (case_id, state),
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
                to_state=state,
                guard_results_ref="[]",
                case_version_before=1,
                case_version_after=2,
            ),
        )
    connection.commit()
    return case_id


def diverge(connection: psycopg.Connection, case_id: UUID) -> None:
    """Commit a transition without the projection update — a lost projection write."""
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
                case_version_before=2,
                case_version_after=3,
            ),
        )
    connection.commit()


def test_the_operator_sees_the_reason_the_divergence_and_the_recovery(
    migrated_database: str,
) -> None:
    """`21` §4 п. 1: open the view, read `reason_event_id` and the divergence.

    The three things the operator is sent to look for must be in the report, and
    they must agree with what the exit gate will use: the recovery events shown
    are those of this hold episode, matched by causation exactly as the gate
    matches them.
    """
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    diverge(setup, case_id)
    held = [d for d in invariant_monitor.scan_and_hold(setup) if d.case_id == case_id]
    assert len(held) == 1
    register_defect(
        setup,
        case_id,
        expected_case_version=2,
        defect_class="NOTE",
        criterion="synthetic-criterion",
        rationale="synthetic cause of the divergence",
    )
    setup.close()

    operator = operator_connection(migrated_database)
    try:
        report = read_case(operator, case_id)
        text = render(report)
    finally:
        operator.close()

    assert report.hold.active is True
    assert report.hold.reason_event_id is not None
    assert report.hold.reason_event_type == "DIAGNOSTIC_HOLD_ENTERED"
    assert "PROJECTION_VS_LEDGER" in (report.hold.reason_payload or "")

    assert [d.code for d in report.divergences] == [DivergenceCode.PROJECTION_VS_LEDGER]

    assert [kind for _, kind, _, _ in report.hold.recovery_events] == ["DEFECT_REGISTERED"]

    assert str(report.hold.reason_event_id) in text
    assert "DIAGNOSTIC HOLD — active" in text
    assert "INTEGRITY WARNINGS (1)" in text
    assert "DEFECT_REGISTERED" in text


def test_a_hold_with_nothing_compensated_says_the_exit_will_refuse(
    migrated_database: str,
) -> None:
    """The view tells the operator where they stand against the exit gate."""
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    enter_diagnostic_hold(setup, case_id, reason="synthetic admin hold", actor_type="admin")
    setup.close()

    operator = operator_connection(migrated_database)
    try:
        text = render(read_case(operator, case_id))
    finally:
        operator.close()
    assert "recovery commands in this episode: none — the exit gate will refuse" in text


def test_viewing_changes_nothing(migrated_database: str) -> None:
    """A view that altered what it reports would be worse than no view."""
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    diverge(setup, case_id)
    invariant_monitor.scan_and_hold(setup)

    def fingerprint() -> tuple:
        with setup.cursor() as cursor:
            return (
                cursor.execute(
                    "SELECT current_state, case_version, diagnostic_hold, reason_event_id"
                    " FROM case_record WHERE id = %s",
                    (case_id,),
                ).fetchone(),
                cursor.execute("SELECT count(*) FROM event").fetchone(),
                cursor.execute("SELECT count(*) FROM state_transition").fetchone(),
                cursor.execute("SELECT count(*) FROM outbox").fetchone(),
                cursor.execute("SELECT count(*) FROM defect").fetchone(),
            )

    before = fingerprint()
    setup.rollback()

    operator = operator_connection(migrated_database)
    try:
        for _ in range(3):
            read_case(operator, case_id)
    finally:
        operator.close()

    after = fingerprint()
    setup.close()
    assert before == after


def test_the_view_refuses_the_writes_its_role_is_otherwise_allowed(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only belongs to the transaction the view opens, not to the caller.

    The write is attempted **inside a real `read_case` call**, by wrapping the
    scan the view runs partway through assembling the report. A test that opened
    its own read-only transaction would prove that read-only transactions are
    read-only; this one fails if the guarantee is removed from the view.

    Under `pls_monitor` both statements are permitted by privilege — that is what
    `PLS-074` and `PLS-076` grant, asserted here before being refused.
    """
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    setup.close()

    operator = operator_connection(migrated_database)
    try:
        with operator.cursor() as cursor:
            assert cursor.execute(
                "SELECT has_table_privilege('pls_monitor', 'event', 'INSERT')"
            ).fetchone() == (True,)
            assert cursor.execute(
                "SELECT has_column_privilege('pls_monitor', 'case_record',"
                " 'diagnostic_hold', 'UPDATE')"
            ).fetchone() == (True,)
        operator.rollback()

        attempts = (
            (
                "INSERT INTO event (id, case_id, type, actor_type, occurred_at)"
                " VALUES (%s, %s, 'DIAGNOSTIC_HOLD_ENTERED', 'system', now())",
                (uuid7(), case_id),
            ),
            ("UPDATE case_record SET diagnostic_hold = true WHERE id = %s", (case_id,)),
        )
        for sql, params in attempts:
            real_scan = diagnostic_view.scan

            def write_from_inside_the_view(cursor, scoped_case_id=None, _sql=sql, _p=params):
                cursor.execute(_sql, _p)  # refused by the view's own transaction
                return real_scan(cursor, scoped_case_id)

            monkeypatch.setattr(diagnostic_view, "scan", write_from_inside_the_view)
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                diagnostic_view.read_case(operator, case_id)
            operator.rollback()
            monkeypatch.setattr(diagnostic_view, "scan", real_scan)
    finally:
        operator.close()

    observer = psycopg.connect(migrated_database)
    try:
        with observer.cursor() as cursor:
            assert cursor.execute(
                "SELECT diagnostic_hold FROM case_record WHERE id = %s", (case_id,)
            ).fetchone() == (False,)
            assert cursor.execute(
                "SELECT count(*) FROM event WHERE case_id = %s AND type ="
                " 'DIAGNOSTIC_HOLD_ENTERED'",
                (case_id,),
            ).fetchone() == (0,)
    finally:
        observer.close()


def test_the_report_is_taken_from_one_snapshot(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`REPEATABLE READ`, not merely `READ ONLY` (review finding 1).

    A commit landing partway through the report must not be half-visible. The
    concurrent write is committed from inside the view's own run, between the
    case snapshot and the sections read after it; under `READ COMMITTED` the
    later sections would show it, and the report would describe a case that
    never existed in that combination.
    """
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    setup.close()

    writer = psycopg.connect(migrated_database)
    operator = operator_connection(migrated_database)
    try:
        real_scan = diagnostic_view.scan
        committed: list[UUID] = []

        def commit_concurrently_then_scan(cursor, scoped_case_id=None):
            if not committed:
                with writer.cursor() as writer_cursor:
                    committed.append(
                        append_event(
                            writer_cursor,
                            EventRecord(
                                type="SYNTHETIC_CONCURRENT",
                                actor_type="system",
                                case_id=case_id,
                            ),
                        )
                    )
                writer.commit()
            return real_scan(cursor, scoped_case_id)

        monkeypatch.setattr(diagnostic_view, "scan", commit_concurrently_then_scan)
        report = diagnostic_view.read_case(operator, case_id)
    finally:
        operator.close()
        writer.close()

    assert committed, "the concurrent commit never ran; the test proves nothing"
    assert committed[0] not in [event_id for event_id, _, _, _ in report.recent_events], (
        "a commit that landed mid-report is visible in it: the snapshot is not stable"
    )


def test_read_case_refuses_a_connection_with_a_transaction_open(
    db: psycopg.Connection,
) -> None:
    """The isolation level must be set before the first data statement."""
    case_id = seed_case(db)
    with db.cursor() as cursor:
        cursor.execute("SELECT 1")
    with pytest.raises(diagnostic_view.ViewConnectionMisuse):
        diagnostic_view.read_case(db, case_id)
    db.rollback()


def test_an_active_hold_without_a_reason_is_shown_as_damage(
    migrated_database: str,
) -> None:
    """Hiding it as "no hold" would conceal exactly what the view exists to surface."""
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    with setup.cursor() as cursor:
        cursor.execute("UPDATE case_record SET diagnostic_hold = true WHERE id = %s", (case_id,))
    setup.commit()
    setup.close()

    operator = operator_connection(migrated_database)
    try:
        report = diagnostic_view.read_case(operator, case_id)
        text = render(report)
    finally:
        operator.close()

    assert report.hold.active is True
    assert report.hold.reason_missing is True
    assert "DIAGNOSTIC HOLD — active, REASON MISSING" in text


def test_a_dangling_reason_event_is_shown_as_damage(migrated_database: str) -> None:
    """The dangling half of the same branch, exercised directly.

    A `reason_event_id` pointing at no event cannot be produced through any
    supported write: `fk_case_reason_event` (migration 0003) is an immediate,
    non-deferrable foreign key to `event`, and `trg_event_append_only` refuses
    UPDATE and DELETE on `event`, so the referenced row can neither be missed at
    write time nor removed afterwards. The branch is therefore defensive, and
    the state it defends against is unreachable from the database side. It is
    still worth a test: what is asserted is that _read_hold renders the case as
    damage rather than as a hold with a blank reason, and that is a property of
    this code, provable by handing it facts the schema will not produce.
    """
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    setup.commit()

    absent_event = uuid7()
    try:
        with setup.cursor() as cursor:
            facts = load_case_facts(cursor, case_id, lock=False)
            damaged = replace(facts, diagnostic_hold=True, reason_event_id=absent_event)
            hold = diagnostic_view._read_hold(cursor, damaged)
    finally:
        setup.rollback()
        setup.close()

    assert hold.active is True
    assert hold.reason_missing is True
    assert hold.reason_event_id == absent_event
    assert hold.reason_event_type is None

    text = render(CaseDiagnostic(facts=damaged, hold=hold, divergences=()))
    assert "DIAGNOSTIC HOLD — active, REASON MISSING" in text
    assert str(absent_event) in text


def test_an_absent_case_is_reported_without_writing(migrated_database: str) -> None:
    operator = operator_connection(migrated_database)
    try:
        with pytest.raises(CaseNotFound):
            read_case(operator, uuid7())
    finally:
        operator.close()


def test_the_report_carries_every_section_13_4_requires(migrated_database: str) -> None:
    """§13.4 names the composition; absence of a section is a defect of the view."""
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    setup.close()

    operator = operator_connection(migrated_database)
    try:
        text = render(read_case(operator, case_id))
    finally:
        operator.close()

    for section in (
        "DIAGNOSTIC HOLD",
        "INTEGRITY WARNINGS",
        "RECENT EVENTS",
        "ACTIVE TIMERS",
        "PENDING OUTBOX",
        "GATE RECORDS (exact revision)",
        "OPEN INTENTS",
        "ACTIVE AUTHORITIES",
        "AGENT RUNS / CALLS",
    ):
        assert section in text, f"§13.4 requires {section}"
    assert "Editing a row by hand is not a supported operation" in text


def test_the_cli_prints_the_report_for_a_case(migrated_database: str) -> None:
    """The tool an operator actually runs, exercised as a subprocess."""
    setup = psycopg.connect(migrated_database)
    case_id = seed_case(setup)
    diverge(setup, case_id)
    invariant_monitor.scan_and_hold(setup)
    setup.close()

    completed = subprocess.run(
        [sys.executable, "-m", "pls.processes.diagnostic", str(case_id)],
        capture_output=True,
        text=True,
        env={**os.environ, "DATABASE_URL": migrated_database, "PYTHONPATH": str(ROOT / "src")},
        cwd=ROOT,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "DIAGNOSTIC HOLD — active" in completed.stdout
    assert str(case_id) in completed.stdout


def test_the_cli_refuses_bad_input_without_touching_the_database(
    migrated_database: str,
) -> None:
    env = {**os.environ, "DATABASE_URL": migrated_database, "PYTHONPATH": str(ROOT / "src")}
    for args, expected in ((["not-a-uuid"], 2), ([], 2), ([str(uuid7())], 1)):
        completed = subprocess.run(
            [sys.executable, "-m", "pls.processes.diagnostic", *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=ROOT,
            check=False,
        )
        assert completed.returncode == expected, completed.stderr
        assert completed.stdout == ""

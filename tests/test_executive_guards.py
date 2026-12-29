"""Executive guards and the terminal transition bundle.

Contracted routes refuse an unimplemented guard rather than treating it as
passed. A transition into a terminal state has to take the lock and release the
slot, or the next creation is blocked by a case that has already ended. `G26`
reads `terminal_locked_at`, not the state name: a terminal projection that was
never locked is not a case late evidence may annotate.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7
from pls.state_machine import GuardRejected, load_case_facts
from pls.state_machine.executive import GuardUnavailable, TriggerCommand, execute_trigger
from pls.state_machine.guard_expr import G
from pls.state_machine.rules import OutcomeKind, Rule

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the executive mechanism tests",
)

HOME_STATE = "EVIDENCE_COLLECTION"
HOME_TRIGGER = "MAP_COMPLETED"
SYNTHETIC_GUARD = "GXX_SYNTHETIC_MECHANISM_CHECK"


def _rule(**overrides: object) -> Rule:
    fields: dict[str, object] = {
        "id": "RXX",
        "source": "synthetic row for tests/test_executive_guards.py",
        "source_states": frozenset({HOME_STATE}),
        "triggers": (HOME_TRIGGER,),
        "guards": G(SYNTHETIC_GUARD),
        "guard_text": "синтетический guard механизма",
        "outcome_kind": OutcomeKind.STATE_TRANSITION,
        "targets": ("EXPERIMENT_CLOSURE",),
        "required_records": "событие, переход, продвижение projection",
        "confirmation": "Нет",
        "command": "—",
    }
    fields.update(overrides)
    return Rule(**fields)  # type: ignore[arg-type]


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.close()


def seed_case(connection: psycopg.Connection, *, state: str = HOME_STATE) -> UUID:
    case_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
            " VALUES (%s, %s, 1, 'std', 'UTC')",
            (case_id, state),
        )
        cursor.execute(
            "INSERT INTO event (id, case_id, type, actor_type, occurred_at)"
            " VALUES (%s, %s, 'CASE_SUBMITTED', 'user', now())",
            (uuid7(), case_id),
        )
    connection.commit()
    return case_id


def command_for(case_id: UUID, key: str) -> TriggerCommand:
    return TriggerCommand(
        trigger_id=HOME_TRIGGER,
        actor_type="system",
        idempotency_key=key,
        case_id=case_id,
        expected_case_version=1,
    )


def count(connection: psycopg.Connection, sql: str, params: tuple[object, ...]) -> int:
    with connection.cursor() as cursor:
        return cursor.execute(sql, params).fetchone()[0]


def test_a_contracted_rule_whose_guard_has_no_verdict_refuses(
    db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A contract without a guard implementation is still a closed evaluation.

    Closed catalogue routes never reach `evaluate_guards`. Once a later task
    adds a contract, an unimplemented `G`-guard must still refuse by name
    rather than pass, and the refusal must write nothing.
    """
    from pls.state_machine import executive, resolver

    rule = _rule(guards=G("G01_SCOPE"), guard_text="`G01_SCOPE`")
    monkeypatch.setattr(resolver, "RULE_CATALOG", (*resolver.RULE_CATALOG, rule))
    monkeypatch.setitem(
        executive.RULE_CONTRACTS,
        rule.id,
        executive.RuleContract(
            schema=executive.CommandSchema({}),
            preconditions=(),
            writer=executive._apply_transition,
            subject="синтетическая проверка отсутствующего guard",
        ),
    )
    case_id = seed_case(db)
    key = f"guard-unavailable-{case_id}"

    with pytest.raises(GuardUnavailable, match="G01_SCOPE"):
        execute_trigger(db, command_for(case_id, key))

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert (facts.current_state, facts.case_version) == (HOME_STATE, 1)
    assert count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", (key,)) == 0
    assert count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)) == 0


def test_a_terminal_transition_locks_the_case_and_releases_the_slot(
    db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The executive writer, not only the private TB-05 protocol, releases the slot.

    A terminal case that kept the slot would refuse every later creation, which
    is the single-user invariant (`03` §5 `G01_SCOPE`).
    """
    from pls.state_machine import executive, resolver

    rule = _rule(targets=("CLOSED_NOT_COUNTED",), guards=G(SYNTHETIC_GUARD))
    monkeypatch.setattr(resolver, "RULE_CATALOG", (*resolver.RULE_CATALOG, rule))
    monkeypatch.setitem(
        executive.GUARD_IMPLEMENTATIONS,
        SYNTHETIC_GUARD,
        lambda cursor, facts, context, command: (True, "синтетический guard выполнен"),
    )
    monkeypatch.setitem(
        executive.RULE_CONTRACTS,
        rule.id,
        executive.RuleContract(
            schema=executive.CommandSchema({}),
            preconditions=(),
            writer=executive._apply_transition,
            subject="синтетический терминальный переход",
        ),
    )
    case_id = seed_case(db)
    with db.cursor() as cursor:
        cursor.execute("DELETE FROM active_experiment_slot")
        cursor.execute(
            "INSERT INTO active_experiment_slot (user_scope, case_id) VALUES ('single-user', %s)",
            (case_id,),
        )
    db.commit()

    result = execute_trigger(db, command_for(case_id, f"terminal-slot-{case_id}"))

    assert result.to_state == "CLOSED_NOT_COUNTED"
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.current_status == "CLOSED_NOT_COUNTED"
    assert facts.terminal_locked_at is not None
    assert (
        count(db, "SELECT count(*) FROM active_experiment_slot WHERE case_id = %s", (case_id,)) == 0
    )


def test_late_evidence_is_refused_when_the_terminal_lock_was_never_taken(
    db: psycopg.Connection,
) -> None:
    """`G26` reads `terminal_locked_at`. The state name alone is not the lock.

    `ck_case_terminal_lock` keeps a well-formed terminal row locked, so the
    unlocked projection is inserted after dropping that check inside a
    transaction that is rolled back afterwards.
    """
    case_id = uuid7()
    key = f"g26-unlocked-{case_id}"
    try:
        with db.cursor() as cursor:
            cursor.execute("ALTER TABLE case_record DROP CONSTRAINT ck_case_terminal_lock")
            cursor.execute(
                """
                INSERT INTO case_record
                  (id, current_state, current_status, case_version, depth_level, timezone,
                   terminal_locked_at)
                VALUES (%s, 'CLOSED_NOT_COUNTED', 'CLOSED_NOT_COUNTED', 1, 'std', 'UTC', NULL)
                """,
                (case_id,),
            )
        with pytest.raises(GuardRejected, match="terminal case only"):
            execute_trigger(
                db,
                TriggerCommand(
                    trigger_id="LATE_EXTERNAL_RESPONSE_RECEIVED",
                    actor_type="system",
                    idempotency_key=key,
                    case_id=case_id,
                    expected_case_version=1,
                    payload={
                        "provenance": "внешний ответ",
                        "source": "synthetic://source/unlocked",
                        "captured_at": "2026-09-09T00:00:00+00:00",
                        "content_hash": "a" * 64,
                        "strength": "умеренное",
                        "rationale": "синтетическое обоснование",
                    },
                ),
            )
        assert (
            count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", (key,))
            == 0
        )
        assert (
            count(db, "SELECT count(*) FROM late_evidence WHERE terminal_case_id = %s", (case_id,))
            == 0
        )
    finally:
        db.rollback()
        with db.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_case_terminal_lock'
                """
            )
            assert cursor.fetchone() == (1,), "the terminal-lock check must be restored"

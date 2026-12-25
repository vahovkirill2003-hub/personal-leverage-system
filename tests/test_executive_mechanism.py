"""The chain the executive API adds, exercised end to end on a synthetic rule.

`03`'s own state transitions cannot be driven from here: all 58 of them rest on a
guard verdict or an effect contract owned by TB-07…TB-10, so every one is a
closed route. That closes the *routes*, and a closed route proves nothing about
the chain the executive layer itself contributes — loader → resolver → guards →
routing → effect bundle → commit. A refusal before execution never reaches it.

So the chain is exercised on a rule that exists only for this module: a
synthetic row installed into the resolver's catalogue and the contract table
through `monkeypatch`, with a synthetic guard, driven by the **real**
`execute_trigger`, the real resolver, the real `_apply_transition` writer and the
real transaction. What that demonstrates is the mechanism. It does not make any
domain rule implemented, and `test_the_synthetic_rule_never_reaches_production`
keeps the fixture from being mistaken for one.
"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7
from pls.state_machine import GuardRejected, load_case_facts
from pls.state_machine.context import ResolutionContext
from pls.state_machine.guard_expr import NO_GUARDS, G, any_of
from pls.state_machine.rules import OutcomeKind, Routing, Rule
from pls.state_machine.triggers import TRIGGERS

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the executive mechanism tests",
)

#: A state and a registered trigger that no rule of `03` pairs, so the synthetic
#: row is the only candidate and the real resolver still does the choosing.
HOME_STATE = "EVIDENCE_COLLECTION"
HOME_TRIGGER = "MAP_COMPLETED"

SYNTHETIC_GUARD = "GXX_SYNTHETIC_MECHANISM_CHECK"


def _rule(**overrides: object) -> Rule:
    fields: dict[str, object] = {
        "id": "RXX",
        "source": "synthetic row for tests/test_executive_mechanism.py",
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
    """One connection per test; the schema and its cleanup belong to `conftest`."""
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.close()


@pytest.fixture()
def install(monkeypatch: pytest.MonkeyPatch):
    """Install a synthetic rule, guard and contract; production tables untouched.

    `monkeypatch` restores every table after the test, so nothing here can leak
    into another module or into a release.
    """
    from pls.state_machine import executive, resolver

    def _install(
        rule: Rule,
        *,
        guard: object = None,
        writer: object = None,
    ) -> Rule:
        monkeypatch.setattr(resolver, "RULE_CATALOG", (*resolver.RULE_CATALOG, rule))
        monkeypatch.setitem(
            executive.GUARD_IMPLEMENTATIONS,
            SYNTHETIC_GUARD,
            guard
            or (lambda cursor, facts, context, command: (True, "синтетический guard выполнен")),
        )
        monkeypatch.setitem(
            executive.RULE_CONTRACTS,
            rule.id,
            executive.RuleContract(
                schema=executive.CommandSchema({}),
                preconditions=(),
                writer=writer or executive._apply_transition,
                subject="синтетическая проверка механизма",
            ),
        )
        return rule

    return _install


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


def command_for(case_id: UUID, key: str, expected_version: int = 1):
    from pls.state_machine.executive import TriggerCommand

    return TriggerCommand(
        trigger_id=HOME_TRIGGER,
        actor_type="system",
        idempotency_key=key,
        case_id=case_id,
        expected_case_version=expected_version,
    )


def count(connection: psycopg.Connection, sql: str, params: tuple[object, ...]) -> int:
    with connection.cursor() as cursor:
        return cursor.execute(sql, params).fetchone()[0]


# --- the pair is free, so the resolver is the one choosing ------------------


def test_the_chosen_pair_resolves_to_nothing_without_the_synthetic_rule(
    db: psycopg.Connection,
) -> None:
    """Otherwise the test would be measuring an ambiguity, not a resolution."""
    from pls.state_machine.resolver import candidates

    assert candidates(HOME_STATE, HOME_TRIGGER, ResolutionContext()) == ()


def test_the_synthetic_rule_never_reaches_production() -> None:
    """The fixture is a fixture: no `RXX` in the catalogue, no `GXX` guard."""
    from pls.state_machine.executive import GUARD_IMPLEMENTATIONS, RULE_CONTRACTS
    from pls.state_machine.rules import RULES_BY_ID

    assert "RXX" not in RULES_BY_ID
    assert "RXX" not in RULE_CONTRACTS
    assert SYNTHETIC_GUARD not in GUARD_IMPLEMENTATIONS


# --- the successful transition: every link of the chain leaves a trace -------


def test_a_state_transition_commits_through_the_real_executive(
    db: psycopg.Connection, install
) -> None:
    """§3.3 end to end: loader → resolver → guards → bundle → commit.

    Checked by what each link left behind, not by the call returning: the event
    carries the trigger's product event, the transition carries both versions and
    the guard verdict, the projection advanced by exactly one, and the receipt
    describes the same outcome a replay would return.
    """
    from pls.state_machine.executive import execute_trigger

    install(_rule())
    case_id = seed_case(db)

    result = execute_trigger(db, command_for(case_id, "mech-1"))

    assert (result.rule_id, result.outcome_kind) == ("RXX", OutcomeKind.STATE_TRANSITION)
    assert (result.from_state, result.to_state) == (HOME_STATE, "EXPERIMENT_CLOSURE")
    assert (result.case_version_before, result.case_version_after) == (1, 2)

    with db.cursor() as cursor:
        cursor.execute("SELECT type, payload_ref FROM event WHERE id = %s", (result.event_id,))
        event_type, payload_ref = cursor.fetchone()
        assert event_type == TRIGGERS[HOME_TRIGGER].product_event
        assert "rule=RXX" in payload_ref

        cursor.execute(
            "SELECT from_state, to_state, case_version_before, case_version_after,"
            " guard_results_ref FROM state_transition WHERE id = %s",
            (result.transition_id,),
        )
        row = cursor.fetchone()
        assert row[:4] == (HOME_STATE, "EXPERIMENT_CLOSURE", 1, 2)
        # The guards step ran and its verdict was recorded, not assumed.
        assert SYNTHETIC_GUARD in row[4]

        facts = load_case_facts(cursor, case_id, lock=False)
    assert (facts.current_state, facts.case_version) == ("EXPERIMENT_CLOSURE", 2)

    assert (
        count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", ("mech-1",))
        == 1
    )

    # A repeat returns the stored outcome rather than transitioning again.
    repeat = execute_trigger(db, command_for(case_id, "mech-1"))
    assert repeat.replayed is True
    assert (repeat.transition_id, repeat.event_id) == (result.transition_id, result.event_id)
    assert count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)) == 1


def test_a_refusing_guard_stops_the_transition_before_any_write(
    db: psycopg.Connection, install
) -> None:
    """The guards step gates the commit; a failed verdict writes nothing."""
    from pls.state_machine.executive import execute_trigger

    install(_rule(), guard=lambda cursor, facts, context, command: (False, "синтетический отказ"))
    case_id = seed_case(db)
    events_before = count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,))

    with pytest.raises(GuardRejected) as raised:
        execute_trigger(db, command_for(case_id, "mech-2"))
    assert SYNTHETIC_GUARD in str(raised.value)

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert (facts.current_state, facts.case_version) == (HOME_STATE, 1)
    assert count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)) == events_before
    assert count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)) == 0
    assert (
        count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", ("mech-2",))
        == 0
    )


def test_a_failure_after_the_writes_begin_rolls_the_whole_bundle_back(
    db: psycopg.Connection, install
) -> None:
    """Atomicity on the transition path, failing *after* the ledger was written.

    The writer appends the event and the transition, then raises. If the bundle
    were not one transaction, the ledger would keep an event for a transition
    that never happened — the one outcome §3.8 forbids.
    """
    from pls.state_machine import executive
    from pls.state_machine.executive import execute_trigger

    def write_then_fail(cursor, command, facts, resolution, outcomes, moment, ids):
        executive._apply_transition(cursor, command, facts, resolution, outcomes, moment, ids)
        raise RuntimeError("синтетический сбой после начала записей")

    install(_rule(), writer=write_then_fail)
    case_id = seed_case(db)
    events_before = count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,))

    with pytest.raises(RuntimeError, match="после начала записей"):
        execute_trigger(db, command_for(case_id, "mech-3"))

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert (facts.current_state, facts.case_version) == (HOME_STATE, 1)
    assert count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)) == events_before
    assert count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)) == 0
    assert (
        count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", ("mech-3",))
        == 0
    )


# --- routing: the target comes from the case's own records -------------------


def _multi_target_rule() -> Rule:
    """A two-target row whose predicate reads one authoritative fact.

    The fact is `planning_entered` — the loader derives it from `state_transition`,
    so the route is decided by a committed ledger row and by nothing else. `03`'s
    own four multi-target rows need `defect`, materiality or the §9.1 evidence
    predicate, all owned by TB-08; the mechanism they would use is this one.
    """
    return _rule(
        targets=("EVIDENCE_COLLECTION", "EXPERIMENT_CLOSURE"),
        routing=Routing(
            name="SYNTHETIC_PLANNING_ENTERED",
            predicate_phrase="входил ли кейс в `EXPERIMENT_PLANNING`",
            resolve=lambda context: (
                "EXPERIMENT_CLOSURE" if context.planning_entered else "EVIDENCE_COLLECTION"
            ),
        ),
    )


def _record_entry_into_planning(connection: psycopg.Connection, case_id: UUID) -> None:
    """A committed ledger row — exactly what the loader reads `planning_entered` from."""
    event_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO event (id, case_id, type, actor_type, occurred_at)"
            " VALUES (%s, %s, 'PLAN_COMPLETED', 'system', now())",
            (event_id, case_id),
        )
        cursor.execute(
            "INSERT INTO state_transition (id, case_id, event_id, from_state, to_state,"
            " guard_results_ref, case_version_before, case_version_after)"
            " VALUES (%s, %s, %s, 'FACT_UNKNOWN_MAPPING', 'EXPERIMENT_PLANNING', '[]', 1, 2)",
            (uuid7(), case_id, event_id),
        )
        cursor.execute("UPDATE case_record SET case_version = 2 WHERE id = %s", (case_id,))
    connection.commit()


@pytest.mark.parametrize(
    ("entered_planning", "expected"),
    [(False, "EVIDENCE_COLLECTION"), (True, "EXPERIMENT_CLOSURE")],
    ids=["predicate false", "predicate true"],
)
def test_routing_computes_the_target_from_a_committed_record(
    db: psycopg.Connection, install, entered_planning: bool, expected: str
) -> None:
    """Same command, same rule; the committed record decides where it goes.

    Between the two runs nothing about the command changes but the version it
    expects — only the ledger differs. That is what `03 v2.1` §9.1 requires of a
    multi-target rule: the target is derived from authoritative context, never
    offered by the caller.
    """
    from pls.state_machine.executive import execute_trigger

    install(_multi_target_rule())
    case_id = seed_case(db)
    version = 1
    if entered_planning:
        _record_entry_into_planning(db, case_id)
        version = 2

    result = execute_trigger(db, command_for(case_id, f"mech-route-{entered_planning}", version))

    assert result.to_state == expected
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT to_state FROM state_transition WHERE id = %s", (result.transition_id,)
        )
        assert cursor.fetchone()[0] == expected
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.current_state == expected


def test_a_routing_predicate_that_decides_nothing_refuses(db: psycopg.Connection, install) -> None:
    """`17 v0.4` §3.3 шаг 7: an undecided route is a refusal, never a default."""
    from pls.state_machine.executive import execute_trigger
    from pls.state_machine.resolver import UnroutableTarget

    install(
        _rule(
            targets=("EVIDENCE_COLLECTION", "EXPERIMENT_CLOSURE"),
            routing=Routing(
                name="SYNTHETIC_UNDECIDED",
                predicate_phrase="предикат не может решить",
                resolve=lambda context: None,
            ),
        )
    )
    case_id = seed_case(db)

    with pytest.raises(UnroutableTarget):
        execute_trigger(db, command_for(case_id, "mech-4"))

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert (facts.current_state, facts.case_version) == (HOME_STATE, 1)
    assert count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)) == 0


def test_a_rule_that_names_no_guard_still_commits(db: psycopg.Connection, install) -> None:
    """`17 v0.6` §1.3: `ВСЕ()` is one empty alternative — a satisfiable condition.

    A row of `03` whose guard column names no `G`-identifier still has a basis.
    Treating that as "no alternatives" would close every such rule.
    """
    from pls.state_machine.executive import execute_trigger

    install(_rule(guards=NO_GUARDS, guard_text="строка без G-guard"))
    case_id = seed_case(db)

    result = execute_trigger(db, command_for(case_id, "mech-empty-guards"))

    assert (result.from_state, result.to_state) == (HOME_STATE, "EXPERIMENT_CLOSURE")
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert (facts.current_state, facts.case_version) == ("EXPERIMENT_CLOSURE", 2)
    assert (
        count(
            db,
            "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s",
            ("mech-empty-guards",),
        )
        == 1
    )


def test_a_rule_with_no_admissible_guard_set_refuses_before_any_write(
    db: psycopg.Connection, install
) -> None:
    """`17 v0.6` §1.3: `ЛЮБОЕ()` is an empty list of alternatives — unsatisfiable.

    Mixing this with the empty-guard case would let a rule with no admissible
    basis commit, which is the defect SGV-4 exists to keep closed.
    """
    from pls.state_machine.executive import execute_trigger

    install(_rule(guards=any_of(), guard_text="нет допустимого основания"))
    case_id = seed_case(db)
    events_before = count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,))

    with pytest.raises(GuardRejected, match="NO_ADMISSIBLE_SET"):
        execute_trigger(db, command_for(case_id, "mech-no-basis"))

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert (facts.current_state, facts.case_version) == (HOME_STATE, 1)
    assert count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)) == events_before
    assert count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)) == 0
    assert (
        count(
            db,
            "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s",
            ("mech-no-basis",),
        )
        == 0
    )


def test_the_caller_cannot_steer_the_route(db: psycopg.Connection, install) -> None:
    """The public surface has no way to name a target, so there is nothing to compare.

    `03 v2.1` §9.1 п. 4 allows a caller-offered target only to be checked against
    the computed one. `17 v0.4` §3.1 goes further and refuses the field outright,
    so on this surface the comparison branch is unreachable — which is stronger,
    and worth pinning so a later revision does not quietly open the field.
    """
    from pls.state_machine.executive import CommandRejected, TriggerCommand

    install(_multi_target_rule())
    case_id = seed_case(db)

    for field in ("to_state", "target", "target_state"):
        with pytest.raises(CommandRejected):
            TriggerCommand(
                trigger_id=HOME_TRIGGER,
                actor_type="system",
                idempotency_key="mech-5",
                case_id=case_id,
                expected_case_version=1,
                payload={field: "EVIDENCE_COLLECTION"},
            )

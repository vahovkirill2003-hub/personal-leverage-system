"""Facts the executive loader must read from canonical rows.

The catalogue tests construct `ResolutionContext` by hand. They do not prove
that `load_authoritative_context` fills those fields from the ledger, the
anchor, or the authority records. A loader that left the defaults in place
would still pass those tests, and every rule whose qualifier reads one of
these facts would then resolve on a case that never entered that stage.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7
from pls.state_machine import load_case_facts
from pls.state_machine.executive import (
    RuleNotExecutable,
    TriggerCommand,
    execute_trigger,
    load_authoritative_context,
)
from pls.state_machine.resolver import NoRuleApplies

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the executive API tests",
)


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.close()


def seed_case(connection: psycopg.Connection, *, state: str = "INTAKE") -> UUID:
    case_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO case_record
              (id, current_state, current_status, case_version, depth_level, timezone)
            VALUES (%s, %s, NULL, 1, 'std', 'UTC')
            """,
            (case_id, state),
        )
        event_id = uuid7()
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


def _insert_event(
    connection: psycopg.Connection, case_id: UUID, event_type: str, *, hours_ago: int
) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO event (id, case_id, type, actor_type, occurred_at)
            VALUES (%s, %s, %s, 'system', now() - (%s * interval '1 hour'))
            """,
            (uuid7(), case_id, event_type, hours_ago),
        )
    connection.commit()


def _insert_transition(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    from_state: str,
    to_state: str,
    version_before: int,
) -> None:
    event_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO event (id, case_id, type, actor_type, occurred_at)
            VALUES (%s, %s, 'SYNTHETIC_LEDGER', 'system', now())
            """,
            (event_id, case_id),
        )
        cursor.execute(
            """
            INSERT INTO state_transition
              (id, case_id, event_id, from_state, to_state, guard_results_ref,
               case_version_before, case_version_after)
            VALUES (%s, %s, %s, %s, %s, '[]', %s, %s)
            """,
            (
                uuid7(),
                case_id,
                event_id,
                from_state,
                to_state,
                version_before,
                version_before + 1,
            ),
        )
    connection.commit()


def _context(connection: psycopg.Connection, case_id: UUID, *, expense_id: UUID | None = None):
    with connection.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
        return load_authoritative_context(cursor, facts, expense_id=expense_id)


def _command(case_id: UUID, trigger_id: str) -> TriggerCommand:
    return TriggerCommand(
        trigger_id=trigger_id,
        actor_type="system",
        idempotency_key=f"{trigger_id}-{uuid7()}",
        case_id=case_id,
        expected_case_version=1,
    )


def _count(connection: psycopg.Connection, sql: str, params: tuple[object, ...]) -> int:
    with connection.cursor() as cursor:
        return cursor.execute(sql, params).fetchone()[0]


def _consent_and_grant(
    connection: psycopg.Connection, case_id: UUID, *, grant_status: str = "active"
) -> tuple[UUID, UUID]:
    intent_id, consent_id, grant_id = uuid7(), uuid7(), uuid7()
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
            VALUES (
                %s, %s,
                (SELECT coalesce(max(revision_number), 0) + 1
                 FROM dossier_revision WHERE dossier_id = %s),
                %s, 'material', now()
            )
            """,
            (revision_id, dossier_id, dossier_id, content_hash),
        )
        cursor.execute(
            """
            INSERT INTO decision_intent
              (id, token_hash, idempotency_key, case_id, revision_id, content_hash, kind,
               subject_refs, amount, currency, purpose, shown_risks_ref, allowed_responses,
               expires_at, nonce)
            VALUES (%s, %s, %s, %s, %s, %s, 'expense', '{}', 100, 'RUB',
                    'синтетическая цель', 'synthetic://risks/1', '[]',
                    now() + interval '1 day', 'n1')
            """,
            (
                intent_id,
                f"{uuid7().hex}{uuid7().hex}",
                f"intent-{intent_id}",
                case_id,
                revision_id,
                content_hash,
            ),
        )
        cursor.execute(
            """
            INSERT INTO consent
              (id, case_id, decision_intent_id, revision_id, content_hash, subject,
               shown_risks_ref, decided_at)
            VALUES (%s, %s, %s, %s, %s, 'расход', 'synthetic://risks/1', now())
            """,
            (consent_id, case_id, intent_id, revision_id, content_hash),
        )
        cursor.execute(
            """
            INSERT INTO authority_grant
              (id, case_id, consent_id, scope_data, scope_amount, scope_currency,
               scope_purpose, status)
            VALUES (%s, %s, %s, '{}', 100, 'RUB', 'синтетическая цель', %s)
            """,
            (grant_id, case_id, consent_id, grant_status),
        )
    connection.commit()
    return consent_id, grant_id


def _expense(
    connection: psycopg.Connection, case_id: UUID, *, grant_status: str = "active"
) -> UUID:
    consent_id, grant_id = _consent_and_grant(connection, case_id, grant_status=grant_status)
    expense_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO expense
              (id, case_id, request_amount, request_currency, request_purpose, request_action_ref,
               request_risk, request_term, authorization_grant_id, consent_id)
            VALUES (%s, %s, 100, 'RUB', 'синтетическая цель', 'synthetic://action/1',
                    'низкий', 'разовый', %s, %s)
            """,
            (expense_id, case_id, grant_id, consent_id),
        )
    connection.commit()
    return expense_id


def test_workload_suspension_is_the_latest_of_the_limit_and_the_resumption(
    db: psycopg.Connection,
) -> None:
    """`03` §10.2: the load pause ends on `USER_ACCEPTED` or `RESUMPTION_CONFIRMED`.

    A loader that treated any `USER_LOAD_LIMIT_REACHED` as still standing would
    keep R72/R73 open after the pause had already ended, and one that ignored a
    later limit would leave those rules unreachable.
    """
    case_id = seed_case(db, state="EXECUTION")
    _insert_event(db, case_id, "USER_LOAD_LIMIT_REACHED", hours_ago=3)
    _insert_event(db, case_id, "RESUMPTION_CONFIRMED", hours_ago=2)
    assert _context(db, case_id).workload_suspended is False

    with pytest.raises(NoRuleApplies):
        execute_trigger(db, _command(case_id, "TR_WORKLOAD_LIMIT_NOT_EXTENDED"))

    _insert_event(db, case_id, "USER_LOAD_LIMIT_REACHED", hours_ago=1)
    assert _context(db, case_id).workload_suspended is True

    with pytest.raises(RuleNotExecutable, match="R72"):
        execute_trigger(db, _command(case_id, "TR_WORKLOAD_LIMIT_NOT_EXTENDED"))
    assert _count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


def test_a_deferred_decision_is_the_latest_of_the_deferral_and_its_close(
    db: psycopg.Connection,
) -> None:
    """R57 applies only in an operational wait; a pending deferral is the other wait.

    `EXTERNAL_WAIT_STARTED` and `DECISION_RECORDED` both close the deferral. A
    loader that keyed only on the existence of `DECISION_DEFERRED` would keep
    R57 switched off after the wait had already returned to the operational kind.
    """
    case_id = seed_case(db, state="PAUSED_EXTERNAL")
    assert _context(db, case_id).deferred_decision_pending is False
    with pytest.raises(RuleNotExecutable, match="R57"):
        execute_trigger(db, _command(case_id, "EXTERNAL_RESPONSE_RECEIVED"))

    _insert_event(db, case_id, "DECISION_DEFERRED", hours_ago=3)
    assert _context(db, case_id).deferred_decision_pending is True
    with pytest.raises(NoRuleApplies):
        execute_trigger(db, _command(case_id, "EXTERNAL_RESPONSE_RECEIVED"))

    _insert_event(db, case_id, "EXTERNAL_WAIT_STARTED", hours_ago=1)
    assert _context(db, case_id).deferred_decision_pending is False
    with pytest.raises(RuleNotExecutable, match="R57"):
        execute_trigger(db, _command(case_id, "EXTERNAL_RESPONSE_RECEIVED"))
    assert _count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


def test_the_first_user_acceptance_is_a_ledger_fact_even_if_the_projection_rewound(
    db: psycopg.Connection,
) -> None:
    """`03` §10.1: preparation timers stop at the first `USER_ACCEPTANCE`.

    The projection can still say `INTAKE` after a rewind. The transition into
    `USER_ACCEPTANCE` is what ends `BEFORE_FIRST_USER_ACCEPTANCE`.
    """
    case_id = seed_case(db, state="INTAKE")
    with pytest.raises(RuleNotExecutable, match="R65"):
        execute_trigger(db, _command(case_id, "PREPARATION_BUDGET_CHECK"))

    _insert_transition(
        db, case_id, from_state="INTAKE", to_state="USER_ACCEPTANCE", version_before=1
    )
    context = _context(db, case_id)
    assert context.first_user_acceptance_entered is True
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.current_state == "INTAKE"

    with pytest.raises(NoRuleApplies):
        execute_trigger(db, _command(case_id, "PREPARATION_BUDGET_CHECK"))
    assert _count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


def test_a_user_acceptance_projection_counts_even_without_the_ledger_row(
    db: psycopg.Connection,
) -> None:
    """The loader reads the first acceptance from the ledger *or* the projection."""
    case_id = seed_case(db, state="USER_ACCEPTANCE")
    context = _context(db, case_id)
    assert context.first_user_acceptance_entered is True


def test_experiment_started_is_read_from_the_anchor_not_from_the_state(
    db: psycopg.Connection,
) -> None:
    """R75 applies only after `experiment_started_at` exists (`03` §10.3).

    `EXECUTION` alone is not a start: a case can sit in that state before the
    anchor is written. Day-14 without the anchor must not select R75.
    """
    case_id = seed_case(db, state="EXECUTION")
    assert _context(db, case_id).experiment_started is False
    with pytest.raises(NoRuleApplies):
        execute_trigger(db, _command(case_id, "DAY_14_REACHED"))

    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO experiment_anchor
              (case_id, experiment_started_at, accepted_duration_days,
               planned_deadline_at, absolute_deadline_at)
            VALUES (%s, now(), 7, now() + interval '7 days', now() + interval '14 days')
            """,
            (case_id,),
        )
    db.commit()

    assert _context(db, case_id).experiment_started is True
    with pytest.raises(RuleNotExecutable, match="R75"):
        execute_trigger(db, _command(case_id, "DAY_14_REACHED"))
    assert _count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


def test_a_countable_external_action_switches_the_stop_route(
    db: psycopg.Connection,
) -> None:
    """`EXECUTION` + `STOP_TRIGGERED` is R33 before the first action and R19 after it.

    The overlap was decided on that fact (Кирилл, 7 September 2026). A loader
    that never set `countable_external_action` would keep offering the
    pre-action stop after an action had already been performed.
    """
    case_id = seed_case(db, state="EXECUTION")
    _insert_transition(
        db, case_id, from_state="INTAKE", to_state="EXPERIMENT_PLANNING", version_before=1
    )
    assert _context(db, case_id).countable_external_action is False
    with pytest.raises(RuleNotExecutable, match="R33"):
        execute_trigger(db, _command(case_id, "STOP_TRIGGERED"))

    _, grant_id = _consent_and_grant(db, case_id)
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO external_action
              (id, case_id, contract_ref, authority_grant_id, planned_version, executed_at)
            VALUES (%s, %s, 'synthetic://contract/1', %s, 1, now())
            """,
            (uuid7(), case_id, grant_id),
        )
    db.commit()

    assert _context(db, case_id).countable_external_action is True
    with pytest.raises(RuleNotExecutable, match="R19"):
        execute_trigger(db, _command(case_id, "STOP_TRIGGERED"))
    assert _count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


def test_an_authorised_expense_does_not_select_the_blocking_rule(
    db: psycopg.Connection,
) -> None:
    """R74 applies only when `G10` is negative (`03` §10.2 строка 4).

    The trigger name asserts the absence of authorisation; it does not establish
    it. An authorised expense, and a command that names no expense at all, must
    both leave the blocking rule unselected.
    """
    case_id = seed_case(db, state="EXECUTION")
    authorised = _expense(db, case_id)
    context = _context(db, case_id, expense_id=authorised)
    assert context.expense_involved is True
    assert context.expense_authorized is True

    with pytest.raises(NoRuleApplies):
        execute_trigger(
            db,
            _command(case_id, "UNAPPROVED_EXPENSE_DETECTED"),
            expense_id=authorised,
        )
    with pytest.raises(NoRuleApplies):
        execute_trigger(db, _command(case_id, "UNAPPROVED_EXPENSE_DETECTED"))
    assert _count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


def test_an_unauthorised_expense_is_visible_to_the_loader(db: psycopg.Connection) -> None:
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _expense(db, case_id, grant_status="revoked")
    context = _context(db, case_id, expense_id=expense_id)
    assert context.expense_involved is True
    assert context.expense_authorized is False

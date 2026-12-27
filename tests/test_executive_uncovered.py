"""TB-06 contracts the executive suite does not yet pin.

The open routes are creation, pre-Planning dismissal, and late evidence. These
tests cover the remaining fail-closed branches of those routes: an external
action still blocks a dismissal, preparation suspension is the *latest* of the
limit and the approval, the loader treats a Planning projection as Planning,
creation stores the depth and timezone it was given, and a late-evidence
repeat returns the first annotation rather than writing a second one.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7
from pls.state_machine import load_case_facts
from pls.state_machine.executive import (
    PreconditionFailed,
    RuleNotExecutable,
    TriggerCommand,
    execute_trigger,
    expense_authority,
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


def seed_case(connection: psycopg.Connection, *, state: str = "INTAKE", terminal: bool = False):
    case_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO case_record
              (id, current_state, current_status, case_version, depth_level, timezone,
               terminal_locked_at)
            VALUES (%s, %s, %s, 1, 'std', 'UTC', CASE WHEN %s THEN now() ELSE NULL END)
            """,
            (case_id, state, "CLOSED_NOT_COUNTED" if terminal else None, terminal),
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


def dismissal_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "ground": "OUT_OF_DOMAIN",
        "original_request_ref": "synthetic://request/1",
        "reason": "синтетическая причина прекращения",
        "actual_system_time_sec": 42,
    }
    payload.update(overrides)
    return payload


def count(connection: psycopg.Connection, sql: str, params: tuple[object, ...]) -> int:
    with connection.cursor() as cursor:
        return cursor.execute(sql, params).fetchone()[0]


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


def _consent_and_grant(connection: psycopg.Connection, case_id: UUID) -> UUID:
    """A standing grant of this case, with no expense written under it yet."""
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
            VALUES (%s, %s, %s, '{}', 100, 'RUB', 'синтетическая цель', 'active')
            """,
            (grant_id, case_id, consent_id),
        )
    connection.commit()
    return grant_id


def test_an_external_action_blocks_the_dismissal(db: psycopg.Connection) -> None:
    """`03 v2.2` §7: the dismissal record asserts that no external action exists.

    Expense and consent are already checked. An action is the remaining modelled
    path, and it is the first table the precondition reads: a check that skipped
    it would still refuse this case for the grant, but with the wrong fact.
    """
    case_id = seed_case(db)
    grant_id = _consent_and_grant(db, case_id)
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

    with pytest.raises(PreconditionFailed, match="external action") as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key=f"action-blocks-{uuid7()}",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(),
            ),
        )
    assert "R03" in str(raised.value)
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


def test_additional_time_after_the_limit_reopens_an_objective_dismissal(
    db: psycopg.Connection,
) -> None:
    """Suspension is the latest of the two events, not the mere existence of a limit.

    `ADDITIONAL_TIME_APPROVED` is what ends the pause (`03` §10.1). A loader that
    treated any `PREPARATION_LIMIT_REACHED` as still standing would keep R69
    closed after Кирилл had already granted more time.
    """
    case_id = seed_case(db)
    _insert_event(db, case_id, "PREPARATION_LIMIT_REACHED", hours_ago=2)
    _insert_event(db, case_id, "ADDITIONAL_TIME_APPROVED", hours_ago=1)

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
        context = load_authoritative_context(cursor, facts)
    assert context.preparation_suspended is False

    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key=f"time-reopened-{uuid7()}",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(),
        ),
    )
    assert result.rule_id == "R03"
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 1
    )


def test_a_later_limit_after_an_approval_suspends_preparation_again(
    db: psycopg.Connection,
) -> None:
    """The later event wins. An approval does not immunise the case against a new limit."""
    case_id = seed_case(db)
    _insert_event(db, case_id, "ADDITIONAL_TIME_APPROVED", hours_ago=2)
    _insert_event(db, case_id, "PREPARATION_LIMIT_REACHED", hours_ago=1)

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
        context = load_authoritative_context(cursor, facts)
    assert context.preparation_suspended is True

    with pytest.raises(RuleNotExecutable, match="R69"):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key=f"limit-again-{uuid7()}",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(),
            ),
        )
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


def test_a_planning_projection_is_planning_even_without_the_ledger_row(
    db: psycopg.Connection,
) -> None:
    """The loader reads Planning from the ledger *or* from the current projection.

    A case whose row already says `EXPERIMENT_PLANNING` has entered Planning.
    Ignoring the projection would leave `planning_entered` false, and a
    suspended dismissal would then resolve as R69 instead of finding no rule.
    """
    case_id = seed_case(db, state="EXPERIMENT_PLANNING")
    _insert_event(db, case_id, "PREPARATION_LIMIT_REACHED", hours_ago=1)

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
        context = load_authoritative_context(cursor, facts)
    assert facts.current_state == "EXPERIMENT_PLANNING"
    assert context.planning_entered is True
    assert context.preparation_suspended is True

    with pytest.raises(NoRuleApplies):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key=f"planning-projection-{uuid7()}",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(),
            ),
        )
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


def test_creation_stores_the_depth_and_timezone_it_was_given(db: psycopg.Connection) -> None:
    """R01 writes the case row from the command: omitted depth is `std`, a named one is kept."""
    with db.cursor() as cursor:
        cursor.execute("DELETE FROM active_experiment_slot")
    db.commit()

    omitted = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="CASE_SUBMITTED",
            actor_type="user",
            idempotency_key=f"depth-default-{uuid7()}",
            payload={
                "message_ref": "synthetic://message/depth-default",
                "materials_ref": "synthetic://materials/depth-default",
                "baseline_ref": "synthetic://baseline/depth-default",
                "timezone": "Asia/Yekaterinburg",
            },
        ),
    )
    with db.cursor() as cursor:
        stored = cursor.execute(
            "SELECT depth_level, timezone FROM case_record WHERE id = %s",
            (omitted.case_id,),
        ).fetchone()
    assert stored == ("std", "Asia/Yekaterinburg")

    with db.cursor() as cursor:
        cursor.execute("DELETE FROM active_experiment_slot")
    db.commit()

    named = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="CASE_SUBMITTED",
            actor_type="user",
            idempotency_key=f"depth-min-{uuid7()}",
            payload={
                "message_ref": "synthetic://message/depth-min",
                "materials_ref": "synthetic://materials/depth-min",
                "baseline_ref": "synthetic://baseline/depth-min",
                "timezone": "UTC",
                "depth_level": "min",
            },
        ),
    )
    with db.cursor() as cursor:
        stored = cursor.execute(
            "SELECT depth_level, timezone FROM case_record WHERE id = %s",
            (named.case_id,),
        ).fetchone()
    assert stored == ("min", "UTC")


def test_a_late_evidence_repeat_returns_the_first_annotation(db: psycopg.Connection) -> None:
    """R77 does not advance `case_version`, so a retry must be recognised by the receipt.

    A version check alone would let the same command write a second evidence
    row: the expected version still matches after the first annotation.
    """
    case_id = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)
    command = TriggerCommand(
        trigger_id="LATE_EXTERNAL_RESPONSE_RECEIVED",
        actor_type="system",
        idempotency_key=f"late-replay-{uuid7()}",
        case_id=case_id,
        expected_case_version=1,
        payload={
            "provenance": "внешний ответ",
            "source": "synthetic://source/replay",
            "captured_at": datetime(2026, 9, 9, tzinfo=UTC),
            "content_hash": "a" * 64,
            "strength": "умеренное",
            "rationale": "синтетическое обоснование",
        },
    )
    first = execute_trigger(db, command)
    again = execute_trigger(db, command)

    assert first.rule_id == "R77"
    assert again.replayed is True
    assert again.event_id == first.event_id
    assert (
        count(db, "SELECT count(*) FROM late_evidence WHERE terminal_case_id = %s", (case_id,)) == 1
    )
    assert count(db, "SELECT count(*) FROM evidence WHERE case_id = %s", (case_id,)) == 1
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.case_version == 1


def _expense_under_grant(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    scope_purpose: str | None,
    valid_until_sql: str,
) -> UUID:
    intent_id, consent_id, grant_id, expense_id = uuid7(), uuid7(), uuid7(), uuid7()
    dossier_id, revision_id = uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
    with connection.cursor() as cursor:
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
            f"""
            INSERT INTO authority_grant
              (id, case_id, consent_id, scope_data, scope_amount, scope_currency,
               scope_purpose, status, valid_until)
            VALUES (%s, %s, %s, '{{}}', 100, 'RUB', %s, 'active', {valid_until_sql})
            """,
            (grant_id, case_id, consent_id, scope_purpose),
        )
        cursor.execute(
            """
            INSERT INTO expense
              (id, case_id, request_amount, request_currency, request_purpose, request_action_ref,
               request_risk, request_term, authorization_grant_id, consent_id)
            VALUES (%s, %s, 100, 'RUB', 'другая цель', 'synthetic://action/1',
                    'низкий', 'разовый', %s, %s)
            """,
            (expense_id, case_id, grant_id, consent_id),
        )
    connection.commit()
    return expense_id


def test_a_grant_with_no_purpose_scope_covers_the_requested_purpose(
    db: psycopg.Connection,
) -> None:
    """`scope_purpose` is nullable. A grant that names no purpose is not a mismatch."""
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _expense_under_grant(db, case_id, scope_purpose=None, valid_until_sql="NULL")

    with db.cursor() as cursor:
        verdict = expense_authority(cursor, case_id, expense_id)
    assert verdict.authorised_on_modelled_terms is True


def test_a_grant_still_inside_its_validity_window_authorises(db: psycopg.Connection) -> None:
    """`valid_until` withholds authority only after it has passed, not merely because it is set."""
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _expense_under_grant(
        db,
        case_id,
        scope_purpose="другая цель",
        valid_until_sql="now() + interval '1 hour'",
    )

    with db.cursor() as cursor:
        verdict = expense_authority(cursor, case_id, expense_id)
    assert verdict.authorised_on_modelled_terms is True

"""TB-06 (second part): the executive API and the commit protocols.

`17 v0.4` §3.1 makes `execute_trigger` the one public way to run a rule of
`03`, for every outcome kind. What is checked here is that the caller cannot
choose the target, the guards or the rule; that each outcome kind commits by
its own protocol and by no other; and that the facts a rule branches on are
read from canonical rows rather than taken on trust — in particular, that an
expense is authorised **as that expense**, not as "the case has some authority".

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from alembic import command as alembic_command
from alembic.config import Config

from pls.ids import uuid7
from pls.state_machine import TerminalLocked, VersionConflict, load_case_facts
from pls.state_machine.executive import (
    CaseDismissed,
    CommandRejected,
    GuardUnavailable,
    LoaderIncomplete,
    TriggerCommand,
    execute_trigger,
    expense_is_authorized,
    load_authoritative_context,
)
from pls.state_machine.resolver import AmbiguousRule, NoRuleApplies
from pls.state_machine.rules import OutcomeKind
from pls.state_machine.triggers import UnknownTrigger

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the executive API tests",
)


@pytest.fixture(scope="module")
def migrated_database() -> str:
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    try:
        alembic_command.upgrade(Config(ROOT / "alembic.ini"), "head")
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
        cursor.execute(
            """
            INSERT INTO state_transition
              (id, case_id, event_id, from_state, to_state, guard_results_ref,
               case_version_before, case_version_after)
            VALUES (%s, %s, %s, NULL, 'INTAKE', '[]', 0, 1)
            """,
            (uuid7(), case_id, _seed_event(cursor, case_id)),
        )
    connection.commit()
    return case_id


def _seed_event(cursor: psycopg.Cursor, case_id: UUID) -> UUID:
    event_id = uuid7()
    cursor.execute(
        """
        INSERT INTO event (id, case_id, type, actor_type, occurred_at)
        VALUES (%s, %s, 'CASE_SUBMITTED', 'user', now())
        """,
        (event_id, case_id),
    )
    return event_id


def dismissal_payload() -> dict[str, object]:
    return {
        "original_request_ref": "synthetic://request/1",
        "reason": "синтетическая причина прекращения",
        "applied_rule": "G27",
        "actual_system_time_sec": 42,
    }


def count(connection: psycopg.Connection, sql: str, params: tuple[object, ...]) -> int:
    with connection.cursor() as cursor:
        return cursor.execute(sql, params).fetchone()[0]


# --- the public surface refuses what it must not accept (§3.1) -------------


def test_the_caller_cannot_name_the_target_the_rule_or_the_guards() -> None:
    """`17 v0.4` §3.1 пп. 1–4: these are computed, and a stray field is fatal."""
    for forbidden in ("to_state", "target", "rule_id", "guards"):
        with pytest.raises(CommandRejected) as raised:
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="k",
                case_id=uuid7(),
                expected_case_version=1,
                payload={forbidden: "EXECUTION"},
            )
        assert forbidden in str(raised.value)


def test_an_unknown_trigger_is_refused_before_any_state_is_read(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    with pytest.raises(UnknownTrigger):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="NOT_A_TRIGGER",
                actor_type="user",
                idempotency_key="k1",
                case_id=case_id,
                expected_case_version=1,
            ),
        )
    assert count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)) == 1


def test_a_version_conflict_refuses_without_effect(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    with pytest.raises(VersionConflict):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="k2",
                case_id=case_id,
                expected_case_version=99,
                payload=dismissal_payload(),
            ),
        )
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


# --- protocol per outcome kind (§3.2) --------------------------------------


def test_an_administrative_disposition_writes_no_transition(db: psycopg.Connection) -> None:
    """§3.4: no `state_transition`, and state, status and version stay put."""
    case_id = seed_case(db)

    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="k3",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(),
        ),
    )

    assert result.rule_id == "R03"
    assert result.outcome_kind is OutcomeKind.ADMINISTRATIVE_DISPOSITION
    assert result.transition_id is None
    assert result.case_version_after == result.case_version_before == 1

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert (facts.current_state, facts.current_status, facts.case_version) == ("INTAKE", None, 1)
    assert (
        count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)) == 1
    )  # only the seeded genesis
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 1
    )


def test_a_dismissed_case_admits_no_further_changing_command(db: psycopg.Connection) -> None:
    """§3.4: the dismissal row is read first and ends the handling of the entry."""
    case_id = seed_case(db)
    execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="k4",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(),
        ),
    )

    with pytest.raises(CaseDismissed):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="INTAKE_ACCEPTED",
                actor_type="user",
                idempotency_key="k5",
                case_id=case_id,
                expected_case_version=1,
            ),
        )


def test_the_slot_is_not_the_mark_of_a_dismissal(db: psycopg.Connection) -> None:
    """§3.4 says so explicitly: the slot is released on terminal statuses too."""
    case_id = seed_case(db, state="EXECUTION")
    with db.cursor() as cursor:
        cursor.execute("DELETE FROM active_experiment_slot WHERE case_id = %s", (case_id,))
    db.commit()

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
        context = load_authoritative_context(cursor, facts)
    assert context.planning_entered is False  # no dismissal was inferred from the missing slot


def test_late_evidence_annotates_a_terminal_case_without_touching_it(
    db: psycopg.Connection,
) -> None:
    """§3.5 and invariant I6: no state, no status, no version, no counting."""
    case_id = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)

    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="LATE_EXTERNAL_RESPONSE_RECEIVED",
            actor_type="system",
            idempotency_key="k6",
            case_id=case_id,
            expected_case_version=1,
            payload={
                "provenance": "внешний ответ",
                "source": "synthetic://source/1",
                "captured_at": "2026-09-08T00:00:00+00:00",
                "content_hash": "a" * 64,
                "strength": "умеренное",
                "rationale": "синтетическое обоснование",
            },
        ),
    )

    assert result.rule_id == "R77"
    assert result.transition_id is None
    assert result.case_version_after == 1

    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.current_status == "CLOSED_NOT_COUNTED"
    assert facts.case_version == 1
    assert (
        count(db, "SELECT count(*) FROM late_evidence WHERE terminal_case_id = %s", (case_id,)) == 1
    )


def test_a_terminal_case_refuses_every_other_kind(db: psycopg.Connection) -> None:
    """`17` §7 I4: only annotation and a linked case remain available."""
    case_id = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)
    with pytest.raises(TerminalLocked):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="MATERIAL_CHANGE_DETECTED",
                actor_type="system",
                idempotency_key="k7",
                case_id=case_id,
                expected_case_version=1,
            ),
        )


def release_slot(connection: psycopg.Connection) -> None:
    """Free the single-user slot so the next synthetic creation can take it."""
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM active_experiment_slot")
    connection.commit()


def test_creation_makes_the_genesis_transition_and_one_case(db: psycopg.Connection) -> None:
    """§3.7: no row to lock, so the receipt and the slot serialise instead."""
    release_slot(db)
    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="CASE_SUBMITTED",
            actor_type="user",
            idempotency_key="k8",
            payload={
                "message_ref": "synthetic://message/1",
                "materials_ref": "synthetic://materials/1",
                "baseline_ref": "synthetic://baseline/1",
                "timezone": "Asia/Yekaterinburg",
            },
        ),
    )

    assert result.rule_id == "R01"
    assert (result.from_state, result.to_state) == (None, "INTAKE")
    assert (result.case_version_before, result.case_version_after) == (0, 1)
    assert (
        count(
            db,
            "SELECT count(*) FROM state_transition WHERE case_id = %s AND from_state IS NULL",
            (result.case_id,),
        )
        == 1
    )


def test_a_repeated_creation_returns_the_stored_outcome_and_no_second_case(
    db: psycopg.Connection,
) -> None:
    """§3.7 and T06: the receipt key means a repeat of the input, not a new case."""
    release_slot(db)
    payload = {
        "message_ref": "synthetic://message/2",
        "materials_ref": "synthetic://materials/2",
        "baseline_ref": "synthetic://baseline/2",
        "timezone": "UTC",
    }
    first = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="CASE_SUBMITTED", actor_type="user", idempotency_key="k9", payload=payload
        ),
    )
    release_slot(db)

    again = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="CASE_SUBMITTED", actor_type="user", idempotency_key="k9", payload=payload
        ),
    )

    assert again.replayed is True
    assert again.case_id == first.case_id
    assert count(db, "SELECT count(*) FROM case_record WHERE id = %s", (first.case_id,)) == 1


def test_a_second_case_cannot_take_the_occupied_slot(db: psycopg.Connection) -> None:
    """§3.7: a slot conflict means `G01_SCOPE` is unmet — a refusal, not a crash."""
    release_slot(db)
    payload = {
        "message_ref": "synthetic://message/3",
        "materials_ref": "synthetic://materials/3",
        "baseline_ref": "synthetic://baseline/3",
        "timezone": "UTC",
    }
    execute_trigger(
        db,
        TriggerCommand(
            trigger_id="CASE_SUBMITTED", actor_type="user", idempotency_key="k14", payload=payload
        ),
    )
    before = count(db, "SELECT count(*) FROM case_record", ())

    with pytest.raises(CommandRejected) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="CASE_SUBMITTED",
                actor_type="user",
                idempotency_key="k15",
                payload=payload,
            ),
        )
    assert "G01_SCOPE" in str(raised.value)
    assert count(db, "SELECT count(*) FROM case_record", ()) == before


# --- the two undecided overlaps stay refused at the executive level --------


def test_the_undecided_overlaps_refuse_through_execute_trigger(db: psycopg.Connection) -> None:
    """The refusal is a property of execution, not only of the resolver."""
    case_id = seed_case(db, state="PAUSED_USER")
    with pytest.raises(AmbiguousRule):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="MATERIAL_CHANGE_DETECTED",
                actor_type="system",
                idempotency_key="k10",
                case_id=case_id,
                expected_case_version=1,
            ),
        )
    assert count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)) == 1


# --- authorisation is read for this expense (§3.3 шаг 4) -------------------


def _revoking_consent(
    cursor: psycopg.Cursor, case_id: UUID, revision_id: UUID, content_hash: str
) -> UUID:
    """The later consent that withdraws an earlier one.

    `consent` is append-only and `revoked_by_consent_id` is a foreign key, so a
    revocation points at a consent that really exists — it cannot be conjured by
    writing an arbitrary id into the column.
    """
    intent_id, consent_id = uuid7(), uuid7()
    cursor.execute(
        """
        INSERT INTO decision_intent
          (id, token_hash, idempotency_key, case_id, revision_id, content_hash, kind,
           subject_refs, amount, currency, purpose, shown_risks_ref, allowed_responses,
           expires_at, nonce)
        VALUES (%s, %s, %s, %s, %s, %s, 'expense', '{}', 100, 'RUB', 'отзыв',
                'synthetic://risks/2', '[]', now() + interval '1 day', 'n2')
        """,
        (
            intent_id,
            f"{uuid7().hex}{uuid7().hex}",
            f"revoke-{intent_id}",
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
        VALUES (%s, %s, %s, %s, %s, 'отзыв расхода', 'synthetic://risks/2', now())
        """,
        (consent_id, case_id, intent_id, revision_id, content_hash),
    )
    return consent_id


def _authorised_expense(
    connection: psycopg.Connection, case_id: UUID, *, revoked: bool = False
) -> UUID:
    """Insert one synthetic expense with its own consent and grant, and return its id."""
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
               shown_risks_ref, decided_at, revoked_by_consent_id)
            VALUES (%s, %s, %s, %s, %s, 'расход', 'synthetic://risks/1', now(), %s)
            """,
            (
                consent_id,
                case_id,
                intent_id,
                revision_id,
                content_hash,
                _revoking_consent(cursor, case_id, revision_id, content_hash) if revoked else None,
            ),
        )
        cursor.execute(
            """
            INSERT INTO authority_grant
              (id, case_id, consent_id, scope_data, scope_amount, scope_currency, status)
            VALUES (%s, %s, %s, '{}', 100, 'RUB', 'active')
            """,
            (grant_id, case_id, consent_id),
        )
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


def test_authorisation_is_a_property_of_the_expense_not_of_the_case(
    db: psycopg.Connection,
) -> None:
    """`PLS-009`: every expense is confirmed separately.

    An authorised expense on the case does not authorise a second one. The test
    would pass against a loader answering "does this case hold any authority",
    so it asks about a *different* expense of the same case and requires a
    negative answer.
    """
    case_id = seed_case(db, state="EXECUTION")
    authorised = _authorised_expense(db, case_id)

    with db.cursor() as cursor:
        assert expense_is_authorized(cursor, case_id, authorised) is True
        assert expense_is_authorized(cursor, case_id, uuid7()) is False

    other_case = seed_case(db, state="EXECUTION")
    with db.cursor() as cursor:
        # The same expense read against another case is not authorised for it.
        assert expense_is_authorized(cursor, other_case, authorised) is False


def test_a_revoked_consent_withdraws_the_authorisation(db: psycopg.Connection) -> None:
    """A revoked consent is not a basis, and the loader reads the revocation.

    `consent` is append-only, so the revocation cannot be applied by UPDATE: the
    row carries `revoked_by_consent_id` from the start. The fixture therefore
    creates the consent already revoked, which is the only shape the schema
    admits — and the point under test is the loader's reading of that column,
    not the mechanism by which it came to hold a value.
    """
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _authorised_expense(db, case_id, revoked=True)

    with db.cursor() as cursor:
        assert expense_is_authorized(cursor, case_id, expense_id) is False


def test_blocking_an_unapproved_expense_needs_the_expense_named(db: psycopg.Connection) -> None:
    """R74 is about one expense; unnamed, it blocks nothing identifiable.

    The negative condition of `03 v2.2` §10.2 строка 4 would otherwise hold
    vacuously — "no authorisation was found" is trivially true when no expense
    was named — and the rule would fire against nothing.
    """
    case_id = seed_case(db, state="EXECUTION")
    with pytest.raises(NoRuleApplies):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="UNAPPROVED_EXPENSE_DETECTED",
                actor_type="system",
                idempotency_key="k11",
                case_id=case_id,
                expected_case_version=1,
            ),
        )

    # Named and unauthorised, the same command blocks the expense.
    expense_id = uuid7()
    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="UNAPPROVED_EXPENSE_DETECTED",
            actor_type="system",
            idempotency_key="k11b",
            case_id=case_id,
            expected_case_version=1,
        ),
        expense_id=expense_id,
    )
    assert result.rule_id == "R74"
    assert result.outcome_kind is OutcomeKind.SELF_TRANSITION
    assert result.to_state == "EXECUTION"
    assert result.case_version_after == 2


# --- refusals rather than invented facts -----------------------------------


def test_a_rule_needing_an_unavailable_fact_is_refused_not_guessed(
    db: psycopg.Connection,
) -> None:
    """`G18_COUNTED` belongs to TB-08; a default here would decide the outcome."""
    case_id = seed_case(db, state="DECISION_UPDATE")
    with pytest.raises(LoaderIncomplete) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="DECISION_RECORDED",
                actor_type="user",
                idempotency_key="k12",
                case_id=case_id,
                expected_case_version=1,
            ),
        )
    assert "TB-08" in str(raised.value)


def test_a_rule_whose_guard_has_no_implementation_is_refused(db: psycopg.Connection) -> None:
    """An unevaluated guard is never treated as passed."""
    case_id = seed_case(db, state="INTAKE")
    with pytest.raises(GuardUnavailable) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="INTAKE_ACCEPTED",
                actor_type="user",
                idempotency_key="k13",
                case_id=case_id,
                expected_case_version=1,
            ),
        )
    assert "G01_SCOPE" in str(raised.value)

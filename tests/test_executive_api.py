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
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7
from pls.state_machine import (
    DiagnosticHoldActive,
    TerminalLocked,
    VersionConflict,
    load_case_facts,
)
from pls.state_machine.executive import (
    CaseDismissed,
    CommandRejected,
    ContextUnavailable,
    ExecutionResult,
    PreconditionFailed,
    ProtocolMismatch,
    RuleNotExecutable,
    TriggerCommand,
    execute_trigger,
    expense_authority,
    load_authoritative_context,
)
from pls.state_machine.resolver import AmbiguousRule
from pls.state_machine.rules import OutcomeKind
from pls.state_machine.triggers import UnknownTrigger

ROOT = Path(__file__).resolve().parents[1]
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


def dismissal_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "ground": "OUT_OF_DOMAIN",
        "original_request_ref": "synthetic://request/1",
        "reason": "синтетическая причина прекращения",
        "actual_system_time_sec": 42,
    }
    payload.update(overrides)
    return payload


def late_evidence_payload() -> dict[str, object]:
    return {
        "provenance": "внешний ответ",
        "source": "synthetic://source/1",
        "captured_at": "2026-09-09T00:00:00+00:00",
        "content_hash": "a" * 64,
        "strength": "умеренное",
        "rationale": "синтетическое обоснование",
    }


def case_snapshot(connection: psycopg.Connection, case_id: UUID) -> tuple[object, ...]:
    """Everything a disposition must leave alone (`17 v0.4` §3.2)."""
    with connection.cursor() as cursor:
        return cursor.execute(
            "SELECT current_state, current_status, case_version, terminal_locked_at"
            " FROM case_record WHERE id = %s",
            (case_id,),
        ).fetchone()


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

    with pytest.raises(PreconditionFailed) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="CASE_SUBMITTED",
                actor_type="user",
                idempotency_key="k15",
                payload=payload,
            ),
        )
    assert "slot" in str(raised.value)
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


def _consent_and_grant_without_expense(connection: psycopg.Connection, case_id: UUID) -> None:
    """An authority that stands on its own, with nothing spent under it yet."""
    _authorised_expense(connection, case_id, with_expense=False)


def _unauthorised_expense(connection: psycopg.Connection, case_id: UUID) -> UUID:
    """A real, structurally complete expense whose grant does not authorise it.

    A "bare" expense cannot exist: `fk_expense_grant_consent` requires a real
    consent and a real grant, so the difference between the two expenses of a
    case is never the presence of the rows — it is whether the grant is active
    and covers the terms. That is precisely what a case-level check misses.
    """
    return _authorised_expense(connection, case_id, grant_status="revoked")


def _authorised_expense(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    revoked: bool = False,
    grant_status: str = "active",
    with_expense: bool = True,
    requested_amount: int = 100,
    requested_purpose: str = "синтетическая цель",
) -> UUID:
    """Insert one synthetic expense with its own consent and grant, and return its id."""
    intent_id, consent_id, grant_id, expense_id = uuid7(), uuid7(), uuid7(), uuid7()
    dossier_id, revision_id = uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
    with connection.cursor() as cursor:
        # One dossier per case: a second expense of the same case reuses it.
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
              (id, case_id, consent_id, scope_data, scope_amount, scope_currency,
               scope_purpose, status)
            VALUES (%s, %s, %s, '{}', 100, 'RUB', 'синтетическая цель', %s)
            """,
            (grant_id, case_id, consent_id, grant_status),
        )
        if not with_expense:
            connection.commit()
            return expense_id
        cursor.execute(
            """
            INSERT INTO expense
              (id, case_id, request_amount, request_currency, request_purpose, request_action_ref,
               request_risk, request_term, authorization_grant_id, consent_id)
            VALUES (%s, %s, %s, 'RUB', %s, 'synthetic://action/1',
                    'низкий', 'разовый', %s, %s)
            """,
            (
                expense_id,
                case_id,
                requested_amount,
                requested_purpose,
                grant_id,
                consent_id,
            ),
        )
    connection.commit()
    return expense_id


def test_authorisation_is_a_property_of_the_expense_not_of_the_case(
    db: psycopg.Connection,
) -> None:
    """`PLS-009`: every expense is confirmed separately.

    Both expenses are real rows of the same case, and only one of them carries a
    consent and a grant of its own. A loader answering "does this case hold any
    authority" would call both authorised, which is the mistake this test exists
    to catch — an id that points at nothing would not catch it.
    """
    case_id = seed_case(db, state="EXECUTION")
    authorised = _authorised_expense(db, case_id)
    unauthorised = _unauthorised_expense(db, case_id)

    with db.cursor() as cursor:
        assert expense_authority(cursor, case_id, authorised).authorised_on_modelled_terms is True
        second = expense_authority(cursor, case_id, unauthorised)
    assert second.expense_exists is True
    assert second.authorised_on_modelled_terms is False

    other_case = seed_case(db, state="EXECUTION")
    with db.cursor() as cursor:
        # The same expense read against another case is not authorised for it.
        assert expense_authority(cursor, other_case, authorised).expense_exists is False


def test_a_revoked_consent_withdraws_the_authorisation(db: psycopg.Connection) -> None:
    """A revoked consent is no basis, and the loader reads the revocation.

    `consent` is append-only, so the revocation cannot be applied by UPDATE: the
    row carries `revoked_by_consent_id` from the start and it points at a consent
    that really exists. What is under test is the loader's reading of it.
    """
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _authorised_expense(db, case_id, revoked=True)

    with db.cursor() as cursor:
        verdict = expense_authority(cursor, case_id, expense_id)
    assert verdict.authorised_on_modelled_terms is False
    assert "revoked" in verdict.reason


def test_an_inactive_grant_is_not_an_authorisation(db: psycopg.Connection) -> None:
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _authorised_expense(db, case_id, grant_status="revoked")

    with db.cursor() as cursor:
        verdict = expense_authority(cursor, case_id, expense_id)
    assert verdict.authorised_on_modelled_terms is False
    assert "not active" in verdict.reason


def test_an_amount_above_the_granted_scope_is_not_authorised(db: psycopg.Connection) -> None:
    """The grant authorises terms, not an expense in the abstract."""
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _authorised_expense(db, case_id, requested_amount=1000)

    with db.cursor() as cursor:
        verdict = expense_authority(cursor, case_id, expense_id)
    assert verdict.authorised_on_modelled_terms is False
    assert "amount" in verdict.reason


def test_a_purpose_outside_the_granted_scope_is_not_authorised(db: psycopg.Connection) -> None:
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _authorised_expense(db, case_id, requested_purpose="другая цель")

    with db.cursor() as cursor:
        verdict = expense_authority(cursor, case_id, expense_id)
    assert verdict.authorised_on_modelled_terms is False
    assert "purpose" in verdict.reason


def test_blocking_an_unapproved_expense_is_a_closed_route(db: psycopg.Connection) -> None:
    """R74 is closed: its fourth mandatory record has no representation.

    `03 v2.2` §10.2 строка 4 requires the expense and the linked action to be
    blocked and cancelled. `expense` and `external_action` are append-only with
    no status column, so three of the four mandatory records could be written and
    the fourth could not — which would be a partial execution reported as a
    success. The route refuses until the schema question is decided.
    """
    case_id = seed_case(db, state="EXECUTION")
    expense_id = _unauthorised_expense(db, case_id)

    with pytest.raises(RuleNotExecutable) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="UNAPPROVED_EXPENSE_DETECTED",
                actor_type="system",
                idempotency_key="k11",
                case_id=case_id,
                expected_case_version=1,
            ),
            expense_id=expense_id,
        )
    assert "append-only" in str(raised.value)
    assert count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)) == 1


# --- refusals rather than invented facts -----------------------------------


def test_a_rule_needing_an_unavailable_fact_is_a_closed_route(db: psycopg.Connection) -> None:
    """`G18_COUNTED` belongs to TB-08; a default here would decide the outcome."""
    case_id = seed_case(db, state="DECISION_UPDATE")
    with pytest.raises(RuleNotExecutable) as raised:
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


def test_a_rule_whose_guard_has_no_implementation_is_a_closed_route(
    db: psycopg.Connection,
) -> None:
    """An unevaluated guard is never treated as passed."""
    case_id = seed_case(db, state="INTAKE")
    with pytest.raises(RuleNotExecutable) as raised:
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


def test_every_rule_is_either_contracted_or_closed_with_a_reason() -> None:
    """No rule falls through: the dispatch has no default branch.

    A rule that is neither contracted nor closed would be executed by whatever
    protocol happened to match its kind, with none of its own conditions checked.
    """
    from pls.state_machine.executive import CLOSED_RULES, RULE_CONTRACTS
    from pls.state_machine.rules import RULE_CATALOG

    for rule in RULE_CATALOG:
        contracted = rule.id in RULE_CONTRACTS
        closed = rule.id in CLOSED_RULES
        assert contracted != closed, rule.id
        if closed:
            assert len(CLOSED_RULES[rule.id]) > 20, rule.id


def test_a_multi_target_rule_is_closed_rather_than_steered_from_outside() -> None:
    """The route is computed from records or the rule does not run at all."""
    import inspect

    from pls.state_machine.executive import CLOSED_RULES
    from pls.state_machine.executive import execute_trigger as entry
    from pls.state_machine.rules import RULE_CATALOG

    assert "routed_target" not in inspect.signature(entry).parameters
    for rule in RULE_CATALOG:
        if rule.multi_target:
            assert rule.id in CLOSED_RULES, rule.id


# --- the conditions `03` states in prose are checked -----------------------


def test_a_dismissal_without_an_admissible_ground_is_refused(db: psycopg.Connection) -> None:
    """`G27` has two halves and the second one is the ground (`03 v2.2` §5).

    A case that has done nothing at all still cannot be dismissed for no stated
    reason: the guard lists five admissible grounds and nothing else counts.
    """
    case_id = seed_case(db)
    from pls.state_machine import GuardRejected

    with pytest.raises(GuardRejected) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="g1",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(ground="ПОТОМУ_ЧТО"),
            ),
        )
    assert "G27_PRE_EXPERIMENT_DISMISSIBLE" in str(raised.value)
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


def test_a_dismissal_on_kirills_decision_needs_his_confirmation(db: psycopg.Connection) -> None:
    """`03 v2.2` §7 and §10.1: when the outcome is his choice, it must be his."""
    case_id = seed_case(db)

    with pytest.raises(PreconditionFailed) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="g2",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(ground="USER_STOPPED_PREPARATION"),
            ),
        )
    assert "confirmation" in str(raised.value)


def test_a_confirmation_from_another_case_is_not_a_confirmation(db: psycopg.Connection) -> None:
    """An id that points somewhere is not the same as a confirmation of this."""
    case_id = seed_case(db)
    other_case = seed_case(db)
    with db.cursor() as cursor:
        cursor.execute("SELECT id FROM event WHERE case_id = %s LIMIT 1", (other_case,))
        foreign_event = cursor.fetchone()[0]

    with pytest.raises(PreconditionFailed) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="g3",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(
                    ground="USER_STOPPED_PREPARATION", user_confirmation_event_id=foreign_event
                ),
            ),
        )
    assert "another case" in str(raised.value)


def test_a_suspended_preparation_is_dismissed_only_with_a_real_confirmation(
    db: psycopg.Connection,
) -> None:
    """R69 (`03 v2.2` §10.1) requires the confirmation outright, and it is checked."""
    case_id = seed_case(db)
    with db.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO event (id, case_id, type, actor_type, occurred_at)
            VALUES (%s, %s, 'PREPARATION_LIMIT_REACHED', 'system', now())
            """,
            (uuid7(), case_id),
        )
        confirmation = uuid7()
        cursor.execute(
            """
            INSERT INTO event (id, case_id, type, actor_type, occurred_at)
            VALUES (%s, %s, 'PRE_EXPERIMENT_DISMISSED', 'user', now())
            """,
            (confirmation, case_id),
        )
    db.commit()

    with pytest.raises(PreconditionFailed):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="g4",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(ground="OUT_OF_DOMAIN"),
            ),
        )

    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="g5",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(
                ground="USER_STOPPED_PREPARATION", user_confirmation_event_id=confirmation
            ),
        ),
    )
    assert result.rule_id == "R69"


def test_an_expense_blocks_the_dismissal(db: psycopg.Connection) -> None:
    """`03 v2.2` §7: the record asserts there was no expense, so that is checked."""
    case_id = seed_case(db)
    _authorised_expense(db, case_id)

    with pytest.raises(PreconditionFailed) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="g6",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(),
            ),
        )
    assert "expense" in str(raised.value)


def test_a_standing_consent_alone_blocks_the_dismissal(db: psycopg.Connection) -> None:
    """ "Отсутствие обязательства" is verified, and not through the expense.

    This case has a consent and an authority grant and **no expense and no
    action**, so a check that looked only at actions and expenses would let the
    dismissal through while an obligation stands. Before Experiment Planning an
    obligation can only have arisen through one of these four modelled paths,
    which is what makes their absence an establishment rather than an assumption.
    """
    case_id = seed_case(db)
    _consent_and_grant_without_expense(db, case_id)

    assert count(db, "SELECT count(*) FROM expense WHERE case_id = %s", (case_id,)) == 0
    assert count(db, "SELECT count(*) FROM external_action WHERE case_id = %s", (case_id,)) == 0

    with pytest.raises(PreconditionFailed) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="g6b",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(),
            ),
        )
    assert "obligation" in str(raised.value)
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


def test_the_applied_rule_is_written_from_the_resolution(db: psycopg.Connection) -> None:
    """The caller does not get to say which rule was applied to its command."""
    case_id = seed_case(db, state="CLARIFICATION")
    execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="g7",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(),
        ),
    )
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT applied_rule, stage FROM pre_experiment_dismissal WHERE case_id = %s",
            (case_id,),
        )
        applied_rule, stage = cursor.fetchone()
    assert applied_rule == "R05"  # `03 v2.2` §7 строка 5, the CLARIFICATION row
    assert stage == "CLARIFICATION"


def test_an_undeclared_payload_field_rejects_the_whole_input(db: psycopg.Connection) -> None:
    """`17 v0.4` §3.1 п. 4: no partial reading, no soft ignoring."""
    case_id = seed_case(db)
    with pytest.raises(CommandRejected) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="g8",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(shortcut="yes"),
            ),
        )
    assert "shortcut" in str(raised.value)
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


def test_a_field_of_the_wrong_type_is_refused(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    with pytest.raises(CommandRejected):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="g9",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(actual_system_time_sec="сорок две секунды"),
            ),
        )


# --- diagnostic hold: the exceptions of `17 v0.4` §5 -----------------------


def test_a_hold_admits_late_evidence_and_refuses_the_rest(db: psycopg.Connection) -> None:
    """§5 lists the exceptions and closes the list; late evidence is on it."""
    case_id = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)
    with db.cursor() as cursor:
        cursor.execute("UPDATE case_record SET diagnostic_hold = true WHERE id = %s", (case_id,))
    db.commit()

    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="LATE_EXTERNAL_RESPONSE_RECEIVED",
            actor_type="system",
            idempotency_key="h1",
            case_id=case_id,
            expected_case_version=1,
            payload=late_evidence_payload(),
        ),
    )
    assert result.rule_id == "R77"

    held = seed_case(db, state="INTAKE")
    with db.cursor() as cursor:
        cursor.execute("UPDATE case_record SET diagnostic_hold = true WHERE id = %s", (held,))
    db.commit()
    with pytest.raises(DiagnosticHoldActive):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="h2",
                case_id=held,
                expected_case_version=1,
                payload=dismissal_payload(),
            ),
        )


# --- idempotency returns what happened, and survives a concurrent repeat ----


def test_a_replay_returns_the_stored_outcome_verbatim(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    first = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="i1",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(),
        ),
    )
    again = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="i1",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(),
        ),
    )
    assert again.replayed is True
    assert (again.rule_id, again.case_id, again.event_id) == (
        first.rule_id,
        first.case_id,
        first.event_id,
    )
    assert again.outcome_kind is first.outcome_kind
    assert (again.case_version_before, again.case_version_after) == (
        first.case_version_before,
        first.case_version_after,
    )


def test_a_concurrent_repeat_gets_the_first_result_not_a_conflict(
    migrated_database: str, db: psycopg.Connection
) -> None:
    """Two connections, one command.

    The second must not be told the version moved under it, and must not be told
    the slot is taken: it sent the same command, so it gets the same answer.
    """
    case_id = seed_case(db)
    command = TriggerCommand(
        trigger_id="PRE_EXPERIMENT_DISMISSED",
        actor_type="user",
        idempotency_key="i2",
        case_id=case_id,
        expected_case_version=1,
        payload=dismissal_payload(),
    )

    other = psycopg.connect(migrated_database)
    try:
        first = execute_trigger(db, command)
        second = execute_trigger(other, command)
    finally:
        other.close()

    assert second.replayed is True
    assert second.event_id == first.event_id
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 1
    )


def test_a_concurrent_repeat_of_a_creation_makes_one_case(migrated_database: str) -> None:
    release_slot(psycopg.connect(migrated_database))
    command = TriggerCommand(
        trigger_id="CASE_SUBMITTED",
        actor_type="user",
        idempotency_key="i3",
        payload={
            "message_ref": "synthetic://message/9",
            "materials_ref": "synthetic://materials/9",
            "baseline_ref": "synthetic://baseline/9",
            "timezone": "UTC",
        },
    )
    one = psycopg.connect(migrated_database)
    two = psycopg.connect(migrated_database)
    try:
        first = execute_trigger(one, command)
        second = execute_trigger(two, command)
        with one.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM case_record WHERE id = %s", (first.case_id,))
            assert cursor.fetchone()[0] == 1
    finally:
        one.close()
        two.close()

    assert second.replayed is True
    assert second.case_id == first.case_id


# --- both undecided overlaps refuse, and leave nothing behind --------------


def test_both_undecided_overlaps_refuse_and_write_nothing(db: psycopg.Connection) -> None:
    """`PLS-080`: the refusal is a property of execution, and it is complete."""
    for trigger_id, key, state, prepare in (
        ("MATERIAL_CHANGE_DETECTED", "o1", "PAUSED_USER", False),
        ("RELEVANCE_LOST", "o2", "PAUSED_USER", True),
    ):
        case_id = seed_case(db, state=state)
        if prepare:  # the second overlap needs the case to have entered Planning
            with db.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO state_transition
                      (id, case_id, event_id, from_state, to_state, guard_results_ref,
                       case_version_before, case_version_after)
                    VALUES (%s, %s, %s, 'FACT_UNKNOWN_MAPPING', 'EXPERIMENT_PLANNING', '[]', 1, 2)
                    """,
                    (uuid7(), case_id, _seed_event(cursor, case_id)),
                )
                cursor.execute("UPDATE case_record SET case_version = 2 WHERE id = %s", (case_id,))
            db.commit()

        events_before = count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,))
        transitions_before = count(
            db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)
        )

        with pytest.raises(AmbiguousRule):
            execute_trigger(
                db,
                TriggerCommand(
                    trigger_id=trigger_id,
                    actor_type="system",
                    idempotency_key=key,
                    case_id=case_id,
                    expected_case_version=2 if prepare else 1,
                ),
            )

        assert (
            count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)) == events_before
        )
        assert (
            count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,))
            == transitions_before
        )
        assert count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


# --- receipt and effects are one thing ------------------------------------


def test_a_failure_after_the_receipt_leaves_neither_receipt_nor_effects(
    db: psycopg.Connection,
) -> None:
    """A receipt without its effects is the one outcome that must be impossible.

    It would make a repeat of the command return a result nothing in the ledger
    supports. The receipt is written before the effects precisely so a duplicate
    queues behind it, which only works because both live or die together — so
    the failure is injected between them, where the danger actually is.
    """
    from pls.state_machine import executive

    case_id = seed_case(db)
    command = TriggerCommand(
        trigger_id="PRE_EXPERIMENT_DISMISSED",
        actor_type="user",
        idempotency_key="a1",
        case_id=case_id,
        expected_case_version=1,
        payload=dismissal_payload(),
    )

    def explode(*args: object, **kwargs: object) -> ExecutionResult:
        raise RuntimeError("synthetic failure between the receipt and the effects")

    contract = executive.RULE_CONTRACTS["R03"]
    with patch.object(executive, "RULE_CONTRACTS", dict(executive.RULE_CONTRACTS)):
        executive.RULE_CONTRACTS["R03"] = replace(contract, writer=explode)
        with pytest.raises(RuntimeError):
            execute_trigger(db, command)

    assert count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )
    assert count(db, "SELECT count(*) FROM event WHERE case_id = %s", (case_id,)) == 1

    # And the command still runs afterwards: nothing was consumed by the failure.
    assert execute_trigger(db, command).rule_id == "R03"


def test_a_failure_inside_the_effects_leaves_no_receipt(db: psycopg.Connection) -> None:
    """The same property from the other side: partial effects roll the receipt back."""
    from pls.state_machine import executive

    case_id = seed_case(db)
    original = executive.RULE_CONTRACTS["R03"].writer

    def half_write(cursor, command, facts, resolution, outcomes, moment, ids):  # type: ignore[no-untyped-def]
        original(cursor, command, facts, resolution, outcomes, moment, ids)
        raise RuntimeError("synthetic failure after part of the effects")

    contract = executive.RULE_CONTRACTS["R03"]
    with patch.object(executive, "RULE_CONTRACTS", dict(executive.RULE_CONTRACTS)):
        executive.RULE_CONTRACTS["R03"] = replace(contract, writer=half_write)
        with pytest.raises(RuntimeError):
            execute_trigger(
                db,
                TriggerCommand(
                    trigger_id="PRE_EXPERIMENT_DISMISSED",
                    actor_type="user",
                    idempotency_key="a2",
                    case_id=case_id,
                    expected_case_version=1,
                    payload=dismissal_payload(),
                ),
            )

    assert count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


def test_a_writer_that_diverges_from_its_receipt_is_refused(db: psycopg.Connection) -> None:
    """The receipt promises an outcome; the effects must be that outcome."""
    from pls.state_machine import executive

    case_id = seed_case(db)
    original = executive.RULE_CONTRACTS["R03"].writer

    def drifting(cursor, command, facts, resolution, outcomes, moment, ids):  # type: ignore[no-untyped-def]
        result = original(cursor, command, facts, resolution, outcomes, moment, ids)
        return replace(result, case_version_after=result.case_version_after + 1)

    contract = executive.RULE_CONTRACTS["R03"]
    with patch.object(executive, "RULE_CONTRACTS", dict(executive.RULE_CONTRACTS)):
        executive.RULE_CONTRACTS["R03"] = replace(contract, writer=drifting)
        with pytest.raises(ProtocolMismatch):
            execute_trigger(
                db,
                TriggerCommand(
                    trigger_id="PRE_EXPERIMENT_DISMISSED",
                    actor_type="user",
                    idempotency_key="a3",
                    case_id=case_id,
                    expected_case_version=1,
                    payload=dismissal_payload(),
                ),
            )
    assert count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


def _blocked_backends(connection: psycopg.Connection) -> int:
    """How many backends are waiting on a lock right now.

    The overlap this test needs is observable rather than assumed: PostgreSQL
    reports a backend blocked on the receipt's unique index, so the test waits
    for that state instead of hoping the scheduler produced it.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*) FROM pg_stat_activity
            WHERE wait_event_type = 'Lock' AND state = 'active' AND pid <> pg_backend_pid()
            """
        )
        return cursor.fetchone()[0]


def test_a_second_command_queues_on_the_key_and_replays(migrated_database: str) -> None:
    """The interleaving is constructed, not awaited.

    The first command is held open inside an outer transaction — psycopg nests
    `connection.transaction()` as a savepoint, so its rows exist and are
    uncommitted. The second command then enters on its own connection and is
    *verified* to be blocked before the first commits. That is the exact window
    the receipt-first order exists for: the loser waits on the command key, not
    on the slot and not on the case version.
    """
    release_slot(psycopg.connect(migrated_database))
    # A key of its own per run: a leftover receipt from an earlier run against
    # the same database would otherwise be replayed instantly and the overlap
    # this test constructs would never happen — it would pass without testing.
    key = f"queued-{uuid7()}"
    command = TriggerCommand(
        trigger_id="CASE_SUBMITTED",
        actor_type="user",
        idempotency_key=key,
        payload={
            "message_ref": f"synthetic://message/{key}",
            "materials_ref": "synthetic://materials/q1",
            "baseline_ref": "synthetic://baseline/q1",
            "timezone": "UTC",
        },
    )

    holder = psycopg.connect(migrated_database)
    follower = psycopg.connect(migrated_database)
    observer = psycopg.connect(migrated_database)
    observer.autocommit = True
    second: list[ExecutionResult] = []
    failures: list[BaseException] = []

    def run_follower() -> None:
        try:
            second.append(execute_trigger(follower, command))
        except BaseException as error:  # noqa: BLE001 - reported, not swallowed
            failures.append(error)

    try:
        with holder.transaction():  # outer: keeps the first command uncommitted
            first = execute_trigger(holder, command)

            thread = threading.Thread(target=run_follower)
            thread.start()

            # Wait until the follower is demonstrably blocked on a lock.
            deadline = time.monotonic() + 10
            while _blocked_backends(observer) == 0:
                assert time.monotonic() < deadline, (
                    f"the second command never blocked; failures={failures} second={second}"
                )
                assert not failures, failures
                time.sleep(0.05)

            # It is blocked, and it has written nothing anyone can see.
            assert (
                count(observer, "SELECT count(*) FROM case_record WHERE id = %s", (first.case_id,))
                == 0
            )
        # holder commits here; the follower's insert now fails on the key.
        thread.join(timeout=30)
    finally:
        holder.close()
        follower.close()
        observer.close()

    assert failures == []
    assert len(second) == 1
    assert second[0].replayed is True
    assert second[0].case_id == first.case_id
    assert second[0].event_id == first.event_id

    audit = psycopg.connect(migrated_database)
    try:
        # One case, and no orphan from the loser's rolled-back attempt.
        assert count(audit, "SELECT count(*) FROM case_record", ()) >= 1
        assert count(audit, "SELECT count(*) FROM event WHERE case_id = %s", (first.case_id,)) == 1
        assert (
            count(
                audit,
                "SELECT count(*) FROM command_receipt"
                " WHERE command_type = %s AND idempotency_key = %s",
                ("CASE_SUBMITTED", key),
            )
            == 1
        )
        # The loser wrote a `case_record` row of its own before it blocked. If
        # its rollback had not taken that row with it, this command's message
        # would appear in two cases instead of one.
        assert (
            count(
                audit,
                "SELECT count(*) FROM event WHERE payload_ref LIKE %s",
                (f"%synthetic://message/{key}%",),
            )
            == 1
        )
    finally:
        audit.close()


# --- the key names a command, not a counter ------------------------------


def test_the_same_key_with_a_different_payload_is_refused(db: psycopg.Connection) -> None:
    """An idempotency key promises "you have seen this"; it must be true.

    Returning the first outcome for a command that differs would answer a
    question nobody asked, and executing it would break the promise the key
    makes. Both are refused, and nothing is written.
    """
    case_id = seed_case(db)
    first = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="f1",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(),
        ),
    )

    other_case = seed_case(db)
    for changed in (
        dismissal_payload(reason="другая причина"),
        dismissal_payload(ground="RELEVANCE_LOST"),
    ):
        with pytest.raises(CommandRejected) as raised:
            execute_trigger(
                db,
                TriggerCommand(
                    trigger_id="PRE_EXPERIMENT_DISMISSED",
                    actor_type="user",
                    idempotency_key="f1",
                    case_id=case_id,
                    expected_case_version=1,
                    payload=changed,
                ),
            )
        assert "different command" in str(raised.value)

    # The same key against another case is a different command too.
    with pytest.raises(CommandRejected):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="f1",
                case_id=other_case,
                expected_case_version=1,
                payload=dismissal_payload(),
            ),
        )

    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (other_case,))
        == 0
    )
    assert count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (other_case,)) == 0
    # The original command still replays unchanged.
    again = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="f1",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(),
        ),
    )
    assert again.replayed is True
    assert again.event_id == first.event_id


def test_the_fingerprint_ignores_who_relayed_the_command(db: psycopg.Connection) -> None:
    """A retry carrying another `actor_id` is still the same command.

    Not a judgement call: `17 v0.4` §1.1 lists what a command carries — typed
    payload, **`actor` (user/system/timer/admin)**, `idempotency_key`,
    `expected_case_version`. The actor is a *kind*, and the fingerprint includes
    it. `actor_id` is not part of the command contract at all; it appears in
    `14 v0.4` §3.3 as a column of `event`, recording who was seen, not as an
    input that decides what the command does. Including it would refuse a
    legitimate retry from another session for a difference the contract does not
    recognise.

    A different `actor_type`, by contrast, *is* a different command and is
    refused — the case below the retry.
    """
    case_id = seed_case(db)
    base = dict(
        trigger_id="PRE_EXPERIMENT_DISMISSED",
        actor_type="user",
        idempotency_key="f2",
        case_id=case_id,
        expected_case_version=1,
        payload=dismissal_payload(),
    )
    first = execute_trigger(db, TriggerCommand(**base, actor_id="session-a"))
    again = execute_trigger(db, TriggerCommand(**base, actor_id="session-b"))
    assert again.replayed is True
    assert again.event_id == first.event_id

    # The kind of actor is part of the contract, so changing it is a different
    # command wearing a used key.
    with pytest.raises(CommandRejected) as raised:
        execute_trigger(
            db,
            TriggerCommand(**{**base, "actor_type": "admin"}, actor_id="session-a"),
        )
    assert "different command" in str(raised.value)


def test_the_single_user_scope_is_enforced_by_the_database(db: psycopg.Connection) -> None:
    """Who may repeat a command is bounded by the pilot being single-user.

    `14 v0.4` §4 keys a repeat on `(command_type, idempotency_key)` and says
    nothing about the caller, so the executive checks nothing further. What
    bounds the caller is not application code at all: the slot admits one scope
    and one only, and an external action admits one executor. Both are `CHECK`
    constraints, so this is a property of the database rather than of whoever
    calls it — which is why the absence of a caller check above is a fit with
    `14` §4 and not a hole in it.
    """
    with db.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*) FROM pg_constraint
            WHERE conrelid = 'active_experiment_slot'::regclass
              AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%single-user%'
            """
        )
        assert cursor.fetchone()[0] == 1

        cursor.execute(
            """
            SELECT count(*) FROM pg_constraint
            WHERE conrelid = 'external_action'::regclass
              AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%executed_by%'
            """
        )
        assert cursor.fetchone()[0] == 1

    # And the constraint bites, rather than merely existing.
    with pytest.raises(psycopg.errors.CheckViolation):
        with db.transaction():
            with db.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO active_experiment_slot (user_scope, case_id) VALUES (%s, %s)",
                    ("another-user", uuid7()),
                )


# --- the relevance route into the non-transition commit (§3.4, R63) --------


@pytest.mark.parametrize("state", ["INTAKE", "CLARIFICATION", "FACT_UNKNOWN_MAPPING"])
def test_a_lost_relevance_before_planning_ends_the_entry_without_a_transition(
    db: psycopg.Connection, state: str
) -> None:
    """`03 v2.2` §9 строка 15 (R63) runs the same non-transition commit as R03.

    The entry is closed administratively: a dismissal row appears, and the case
    itself is left exactly as it was — `17 v0.4` §3.2 gives
    `ADMINISTRATIVE_DISPOSITION` no `state_transition` and no version bump.
    """
    case_id = seed_case(db, state=state)
    before = case_snapshot(db, case_id)
    transitions_before = count(
        db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,)
    )

    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="RELEVANCE_LOST",
            actor_type="user",
            idempotency_key=f"rel-{state}",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(ground="RELEVANCE_LOST"),
        ),
    )

    assert result.rule_id == "R63"
    assert result.outcome_kind is OutcomeKind.ADMINISTRATIVE_DISPOSITION
    assert result.transition_id is None
    assert result.to_state is None
    assert result.case_version_after == result.case_version_before == 1

    with db.cursor() as cursor:
        cursor.execute(
            "SELECT applied_rule, disposition, stage FROM pre_experiment_dismissal"
            " WHERE case_id = %s",
            (case_id,),
        )
        assert cursor.fetchone() == ("R63", "PRE_EXPERIMENT_DISMISSED", state)
    assert case_snapshot(db, case_id) == before
    assert (
        count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (case_id,))
        == transitions_before
    )


def test_the_dismissal_records_the_event_that_happened(db: psycopg.Connection) -> None:
    """The ledger names the event, the dismissal row names the disposition.

    R03 is started by `PRE_EXPERIMENT_DISMISSED` and R63 by `RELEVANCE_LOST`
    (`17 v0.4` §1.2, `RecordRelevanceOutcome`). Stamping the disposition on both
    would report an event that did not happen and, worse, lose the relevance
    loss — the fact `G27` reads back when a later command cites it.
    """
    for trigger_id, ground, expected_rule in (
        ("PRE_EXPERIMENT_DISMISSED", "OUT_OF_DOMAIN", "R03"),
        ("RELEVANCE_LOST", "RELEVANCE_LOST", "R63"),
    ):
        case_id = seed_case(db)
        result = execute_trigger(
            db,
            TriggerCommand(
                trigger_id=trigger_id,
                actor_type="user",
                idempotency_key=f"ev-{trigger_id}",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(ground=ground),
            ),
        )
        assert result.rule_id == expected_rule
        with db.cursor() as cursor:
            cursor.execute("SELECT type FROM event WHERE id = %s", (result.event_id,))
            assert cursor.fetchone()[0] == trigger_id
            cursor.execute(
                "SELECT disposition FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,)
            )
            assert cursor.fetchone()[0] == "PRE_EXPERIMENT_DISMISSED"


def test_a_cited_relevance_loss_must_already_be_recorded(db: psycopg.Connection) -> None:
    """Citing a loss and recording one are different acts, and stay different.

    `G27` admits the ground "relevance lost" on the command that records the
    loss. A `PRE_EXPERIMENT_DISMISSED` command does not record it — it refers to
    it — so for that command the ledger must already carry the event.
    """
    from pls.state_machine import GuardRejected

    case_id = seed_case(db)
    with pytest.raises(GuardRejected) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="cite-1",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(ground="RELEVANCE_LOST"),
            ),
        )
    assert "no such event is recorded" in str(raised.value)
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )

    with db.cursor() as cursor:
        cursor.execute(
            "INSERT INTO event (id, case_id, type, actor_type, occurred_at)"
            " VALUES (%s, %s, 'RELEVANCE_LOST', 'user', now())",
            (uuid7(), case_id),
        )
    db.commit()

    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="PRE_EXPERIMENT_DISMISSED",
            actor_type="user",
            idempotency_key="cite-2",
            case_id=case_id,
            expected_case_version=1,
            payload=dismissal_payload(ground="RELEVANCE_LOST"),
        ),
    )
    assert result.rule_id == "R03"


def test_a_missing_fact_is_named_rather_than_reported_as_no_rule(
    db: psycopg.Connection,
) -> None:
    """R54 is covered by `03`; what is missing is the return state, not the row.

    `03 v2.2` §9 строка 6 qualifies the rule as a return before Planning, and
    the recorded return state of a pause has no canonical source until TB-10.
    The context default — no return state — would silently read as "not such a
    return" and the command would be refused as if `03` had no row for it.
    """
    case_id = seed_case(db, state="PAUSED_USER")
    with pytest.raises(ContextUnavailable) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="RELEVANCE_LOST",
                actor_type="user",
                idempotency_key="pause-1",
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(ground="RELEVANCE_LOST"),
            ),
        )
    message = str(raised.value)
    assert "R54" in message and "return_state" in message and "TB-10" in message
    assert count(db, "SELECT count(*) FROM command_receipt WHERE case_id = %s", (case_id,)) == 0


# --- the linked-case commit (§3.6, R78) ------------------------------------


def _no_experiment_is_active(connection: psycopg.Connection) -> None:
    """The world R78 lives in: the old case is closed, so no experiment is active.

    The suite shares one database and other tests leave the single-user slot
    held on purpose. Releasing it here sets up this rule's precondition rather
    than working around it — that the slot must be free is checked by
    `test_a_second_case_cannot_take_the_occupied_slot`, on the same
    precondition, and is not what these tests are about.
    """
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM active_experiment_slot")
    connection.commit()


def _confirmation_event(connection: psycopg.Connection, case_id: UUID) -> UUID:
    """A recorded decision of Кирилл's on this case, as `03` §16.1 requires."""
    event_id = uuid7()
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO event (id, case_id, type, actor_type, occurred_at)"
            " VALUES (%s, %s, 'USER_DECISION_RECORDED', 'user', now())",
            (event_id, case_id),
        )
    connection.commit()
    return event_id


def _register_late_response(connection: psycopg.Connection, case_id: UUID, key: str) -> None:
    """R77 by its own command, because R78 may only follow it (§3.6 п. 1)."""
    execute_trigger(
        connection,
        TriggerCommand(
            trigger_id="LATE_EXTERNAL_RESPONSE_RECEIVED",
            actor_type="system",
            idempotency_key=key,
            case_id=case_id,
            expected_case_version=1,
            payload=late_evidence_payload(),
        ),
    )


def linked_case_payload(confirmation: UUID, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "relation_type": "late_response_requires_new_decision",
        "old_question_ref": "synthetic://question/old",
        "new_question_ref": "synthetic://question/new",
        "baseline_difference_ref": "synthetic://baseline/difference",
        "user_confirmation_event_id": confirmation,
        "message_ref": "synthetic://message/2",
        "materials_ref": "synthetic://materials/2",
        "baseline_ref": "synthetic://baseline/2",
        "timezone": "UTC",
    }
    payload.update(overrides)
    return payload


def test_a_late_response_starts_a_linked_case_and_leaves_the_old_one_closed(
    db: psycopg.Connection,
) -> None:
    """§3.6: the new case is created beside the old one, which does not move.

    Everything the old case carries — state, status, version, terminal lock — is
    what makes it counted or not counted, so a commit that started a new case by
    disturbing any of it would rewrite a finished pilot cycle.
    """
    _no_experiment_is_active(db)
    old_case = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)
    _register_late_response(db, old_case, "lc-late-1")
    confirmation = _confirmation_event(db, old_case)
    before = case_snapshot(db, old_case)

    result = execute_trigger(
        db,
        TriggerCommand(
            trigger_id="TR_LATE_RESPONSE_REQUIRES_NEW_CASE",
            actor_type="user",
            idempotency_key="lc-1",
            case_id=old_case,
            expected_case_version=1,
            payload=linked_case_payload(confirmation),
        ),
    )

    assert result.rule_id == "R78"
    assert result.outcome_kind is OutcomeKind.LINKED_CASE_CREATION
    assert result.case_id == old_case
    assert result.to_state is None
    assert result.case_version_after == result.case_version_before == 1
    assert result.linked_case_id is not None and result.linked_case_id != old_case

    # The old case is untouched, and still the only terminal one.
    assert case_snapshot(db, old_case) == before
    assert count(db, "SELECT count(*) FROM state_transition WHERE case_id = %s", (old_case,)) == 1

    # The new case exists, at the beginning, holding the slot.
    with db.cursor() as cursor:
        new_facts = load_case_facts(cursor, result.linked_case_id, lock=False)
    assert (new_facts.current_state, new_facts.current_status, new_facts.case_version) == (
        "INTAKE",
        None,
        1,
    )
    assert (
        count(
            db,
            "SELECT count(*) FROM active_experiment_slot WHERE case_id = %s",
            (result.linked_case_id,),
        )
        == 1
    )

    # The link itself, and the genesis transition that belongs to the new case.
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT relation_type, old_question_ref, new_question_ref, baseline_difference_ref"
            " FROM linked_case WHERE old_case_id = %s AND new_case_id = %s",
            (old_case, result.linked_case_id),
        )
        assert cursor.fetchone() == (
            "late_response_requires_new_decision",
            "synthetic://question/old",
            "synthetic://question/new",
            "synthetic://baseline/difference",
        )
        cursor.execute(
            "SELECT case_id, from_state, to_state FROM state_transition WHERE id = %s",
            (result.transition_id,),
        )
        assert cursor.fetchone() == (result.linked_case_id, None, "INTAKE")

    # Nothing is carried over (`14 v0.4` §3, anti-inheritance).
    for table in ("gate_record", "consent", "authority_grant", "late_evidence"):
        column = "terminal_case_id" if table == "late_evidence" else "case_id"
        assert (
            count(db, f"SELECT count(*) FROM {table} WHERE {column} = %s", (result.linked_case_id,))
            == 0
        )


def test_a_linked_case_without_a_registered_late_response_writes_nothing(
    db: psycopg.Connection,
) -> None:
    """§16.1 строка 2: the response must be registered before it can justify a case.

    The refusal is the substantive one for this rule — the ordering it depends
    on — and it must leave the database exactly as it was: no case, no slot, no
    link, and no receipt that a repeat could replay.
    """
    _no_experiment_is_active(db)
    old_case = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)
    confirmation = _confirmation_event(db, old_case)
    cases_before = count(db, "SELECT count(*) FROM case_record", ())
    links_before = count(db, "SELECT count(*) FROM linked_case", ())

    with pytest.raises(PreconditionFailed) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="TR_LATE_RESPONSE_REQUIRES_NEW_CASE",
                actor_type="user",
                idempotency_key="lc-2",
                case_id=old_case,
                expected_case_version=1,
                payload=linked_case_payload(confirmation),
            ),
        )
    assert "R77 has not run" in str(raised.value)

    assert count(db, "SELECT count(*) FROM case_record", ()) == cases_before
    assert count(db, "SELECT count(*) FROM linked_case", ()) == links_before
    assert count(db, "SELECT count(*) FROM active_experiment_slot", ()) == 0
    assert (
        count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", ("lc-2",)) == 0
    )


def test_a_repeated_linked_case_command_creates_no_second_case(
    db: psycopg.Connection,
) -> None:
    """A repeat returns the first outcome; it does not start another case.

    The slot would refuse a second case anyway, but that is not the reason this
    holds: the repeat never reaches the slot, because the command key is
    recognised first and the stored outcome is returned verbatim.
    """
    _no_experiment_is_active(db)
    old_case = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)
    _register_late_response(db, old_case, "lc-late-3")
    confirmation = _confirmation_event(db, old_case)
    command = TriggerCommand(
        trigger_id="TR_LATE_RESPONSE_REQUIRES_NEW_CASE",
        actor_type="user",
        idempotency_key="lc-3",
        case_id=old_case,
        expected_case_version=1,
        payload=linked_case_payload(confirmation),
    )

    first = execute_trigger(db, command)
    second = execute_trigger(db, command)

    assert second.replayed is True
    assert second.linked_case_id == first.linked_case_id
    assert second.transition_id == first.transition_id
    assert second.event_id == first.event_id
    assert count(db, "SELECT count(*) FROM linked_case WHERE old_case_id = %s", (old_case,)) == 1
    # Scoped to this case: the suite shares one database, so a global count
    # would be answering about other tests' cases rather than about the repeat.
    assert (
        count(
            db,
            "SELECT count(*) FROM case_record WHERE id IN"
            " (SELECT new_case_id FROM linked_case WHERE old_case_id = %s)",
            (old_case,),
        )
        == 1
    )


def test_a_linked_case_needs_a_confirmation_of_this_case(db: psycopg.Connection) -> None:
    """§16.1 строка 2: "Да для запуска нового кейса", and it must be his, here.

    Registering the late response needs no confirmation (R77); starting a case
    on the strength of it always does. A confirmation recorded against another
    case is not one for this one — otherwise any user event anywhere would let a
    new case be launched off somebody else's closed pilot.
    """
    _no_experiment_is_active(db)
    old_case = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)
    _register_late_response(db, old_case, "lc-late-4")
    other_case = seed_case(db)
    foreign = _confirmation_event(db, other_case)

    with pytest.raises(PreconditionFailed) as raised:
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="TR_LATE_RESPONSE_REQUIRES_NEW_CASE",
                actor_type="user",
                idempotency_key="lc-4",
                case_id=old_case,
                expected_case_version=1,
                payload=linked_case_payload(foreign),
            ),
        )
    assert "belongs to another case" in str(raised.value)
    assert count(db, "SELECT count(*) FROM linked_case WHERE old_case_id = %s", (old_case,)) == 0
    assert count(db, "SELECT count(*) FROM active_experiment_slot", ()) == 0

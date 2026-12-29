"""Authority boundaries and fail-closed writes the executive suite does not pin.

`expense_authority` is the negative verdict every later expense rule will read.
A grant that names no currency, a request that sits exactly on the ceiling, or a
grant that does not rest on the expense's own consent must not be treated as
authorisation. The open write routes also have to leave nothing behind when the
database refuses a row the closed schema still admitted: a receipt without its
effect is the outcome a replay would later return as success.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7
from pls.state_machine import TransitionRejected, load_case_facts
from pls.state_machine.executive import (
    TriggerCommand,
    execute_trigger,
    expense_authority,
)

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


def count(connection: psycopg.Connection, sql: str, params: tuple[object, ...]) -> int:
    with connection.cursor() as cursor:
        return cursor.execute(sql, params).fetchone()[0]


def dismissal_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "ground": "OUT_OF_DOMAIN",
        "original_request_ref": "synthetic://request/1",
        "reason": "синтетическая причина прекращения",
        "actual_system_time_sec": 42,
    }
    payload.update(overrides)
    return payload


def _publish_revision(cursor: psycopg.Cursor, case_id: UUID) -> tuple[UUID, str]:
    dossier_id, revision_id = uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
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
    return revision_id, content_hash


def _consent_and_grant(
    cursor: psycopg.Cursor,
    case_id: UUID,
    *,
    scope_amount: int | None = 100,
    scope_currency: str | None = "RUB",
) -> tuple[UUID, UUID]:
    intent_id, consent_id, grant_id = uuid7(), uuid7(), uuid7()
    revision_id, content_hash = _publish_revision(cursor, case_id)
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
        VALUES (%s, %s, %s, '{}', %s, %s, 'синтетическая цель', 'active')
        """,
        (grant_id, case_id, consent_id, scope_amount, scope_currency),
    )
    return consent_id, grant_id


def _insert_expense(
    cursor: psycopg.Cursor,
    case_id: UUID,
    *,
    consent_id: UUID,
    grant_id: UUID,
    amount: int = 100,
) -> UUID:
    expense_id = uuid7()
    cursor.execute(
        """
        INSERT INTO expense
          (id, case_id, request_amount, request_currency, request_purpose, request_action_ref,
           request_risk, request_term, authorization_grant_id, consent_id)
        VALUES (%s, %s, %s, 'RUB', 'синтетическая цель', 'synthetic://action/1',
                'низкий', 'разовый', %s, %s)
        """,
        (expense_id, case_id, amount, grant_id, consent_id),
    )
    return expense_id


def test_an_amount_equal_to_the_granted_ceiling_is_authorised(db: psycopg.Connection) -> None:
    """The grant covers its ceiling. `amount > scope_amount` is the refusal, not `>=`."""
    case_id = seed_case(db, state="EXECUTION")
    with db.cursor() as cursor:
        consent_id, grant_id = _consent_and_grant(cursor, case_id, scope_amount=100)
        expense_id = _insert_expense(
            cursor, case_id, consent_id=consent_id, grant_id=grant_id, amount=100
        )
        verdict = expense_authority(cursor, case_id, expense_id)
    db.commit()
    assert verdict.authorised_on_modelled_terms is True


def test_a_grant_with_no_currency_scope_does_not_authorise(db: psycopg.Connection) -> None:
    """`scope_currency` is nullable. A grant that names no currency covers none."""
    case_id = seed_case(db, state="EXECUTION")
    with db.cursor() as cursor:
        consent_id, grant_id = _consent_and_grant(cursor, case_id, scope_currency=None)
        expense_id = _insert_expense(cursor, case_id, consent_id=consent_id, grant_id=grant_id)
        verdict = expense_authority(cursor, case_id, expense_id)
    db.commit()
    assert verdict.expense_exists is True
    assert verdict.authorised_on_modelled_terms is False
    assert "currency" in verdict.reason


def test_a_grant_that_does_not_rest_on_the_expense_consent_is_not_authority(
    db: psycopg.Connection,
) -> None:
    """The loader joins the grant on the expense's own consent (`PLS-009`).

    `fk_expense_grant_consent` currently refuses that pairing. The join is the
    remaining defence if the constraint ever fails, so the test drops it inside
    a transaction and rolls the DDL back afterwards.
    """
    case_id = seed_case(db, state="EXECUTION")
    try:
        with db.cursor() as cursor:
            cursor.execute("ALTER TABLE expense DROP CONSTRAINT fk_expense_grant_consent")
            consent_a, _grant_a = _consent_and_grant(cursor, case_id)
            _consent_b, grant_b = _consent_and_grant(cursor, case_id)
            expense_id = _insert_expense(cursor, case_id, consent_id=consent_a, grant_id=grant_b)
            verdict = expense_authority(cursor, case_id, expense_id)
        assert verdict.expense_exists is True
        assert verdict.authorised_on_modelled_terms is False
        assert "no authority grant" in verdict.reason
    finally:
        db.rollback()
        with db.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1 FROM pg_constraint
                WHERE conname = 'fk_expense_grant_consent'
                """
            )
            assert cursor.fetchone() == (1,), "the grant-consent FK must be restored"


def test_a_command_against_a_missing_case_writes_nothing(db: psycopg.Connection) -> None:
    missing = uuid7()
    key = f"missing-case-{missing}"
    with pytest.raises(TransitionRejected, match="does not exist"):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key=key,
                case_id=missing,
                expected_case_version=1,
                payload=dismissal_payload(),
            ),
        )
    assert count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", (key,)) == 0
    assert count(db, "SELECT count(*) FROM case_record WHERE id = %s", (missing,)) == 0


def test_late_evidence_whose_hash_the_schema_refuses_leaves_no_receipt(
    db: psycopg.Connection,
) -> None:
    """The closed schema admits any string; `evidence.content_hash` does not.

    The receipt is written before the evidence row. If that insert fails, the
    receipt must roll back with it, or a retry would replay a success that never
    stored the annotation.
    """
    case_id = seed_case(db, state="CLOSED_NOT_COUNTED", terminal=True)
    key = f"late-bad-hash-{case_id}"
    with pytest.raises(psycopg.Error):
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
                    "source": "synthetic://source/bad-hash",
                    "captured_at": "2026-09-09T00:00:00+00:00",
                    "content_hash": "not-a-canonical-hash",
                    "strength": "умеренное",
                    "rationale": "синтетическое обоснование",
                },
            ),
        )
    db.rollback()
    assert count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", (key,)) == 0
    assert (
        count(db, "SELECT count(*) FROM late_evidence WHERE terminal_case_id = %s", (case_id,)) == 0
    )
    assert count(db, "SELECT count(*) FROM evidence WHERE case_id = %s", (case_id,)) == 0
    with db.cursor() as cursor:
        facts = load_case_facts(cursor, case_id, lock=False)
    assert facts.case_version == 1


def test_a_dismissal_with_negative_system_time_leaves_no_receipt(
    db: psycopg.Connection,
) -> None:
    """The schema admits any number; `actual_system_time_sec >= 0` does not."""
    case_id = seed_case(db)
    key = f"dismiss-negative-time-{case_id}"
    with pytest.raises(psycopg.Error):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key=key,
                case_id=case_id,
                expected_case_version=1,
                payload=dismissal_payload(actual_system_time_sec=-1),
            ),
        )
    db.rollback()
    assert count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", (key,)) == 0
    assert (
        count(db, "SELECT count(*) FROM pre_experiment_dismissal WHERE case_id = %s", (case_id,))
        == 0
    )


def test_creation_with_an_unknown_depth_writes_no_case_and_takes_no_slot(
    db: psycopg.Connection,
) -> None:
    """`depth_level` is a closed set. A creation the schema CHECK refuses must
    not occupy the single-user slot or leave a receipt a retry would honour.
    """
    with db.cursor() as cursor:
        cursor.execute("DELETE FROM active_experiment_slot")
    db.commit()

    key = f"depth-unknown-{uuid7()}"
    with pytest.raises(psycopg.Error):
        execute_trigger(
            db,
            TriggerCommand(
                trigger_id="CASE_SUBMITTED",
                actor_type="user",
                idempotency_key=key,
                payload={
                    "message_ref": "synthetic://message/depth-unknown",
                    "materials_ref": "synthetic://materials/depth-unknown",
                    "baseline_ref": "synthetic://baseline/depth-unknown",
                    "timezone": "UTC",
                    "depth_level": "deep",
                },
            ),
        )
    db.rollback()
    assert count(db, "SELECT count(*) FROM command_receipt WHERE idempotency_key = %s", (key,)) == 0
    assert count(db, "SELECT count(*) FROM active_experiment_slot", ()) == 0
    assert (
        count(
            db,
            "SELECT count(*) FROM case_record WHERE timezone = %s AND depth_level = %s",
            ("UTC", "deep"),
        )
        == 0
    )

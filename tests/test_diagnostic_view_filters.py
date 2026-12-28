"""The diagnostic view's section filters (`21` §4, architecture §13.4).

The existing suite checks that every §13.4 heading is present. It does not
check that a heading's rows are the live ones: a fired timer, a delivered
notification, a consumed intent or a revoked grant shown as current would
send the operator after work that is already finished. Another case's rows
must not appear either.

Every fixture value is synthetic (`22` §0.3); no real personal data appears.
"""

from __future__ import annotations

import os
from uuid import UUID

import psycopg
import pytest

from pls.event_ledger import EventRecord, append_event
from pls.ids import uuid7
from pls.observability.diagnostic_view import RECENT_EVENTS, read_case, render

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the diagnostic view tests",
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
            VALUES (%s, 'EXECUTION', 1, 'std', 'UTC')
            """,
            (case_id,),
        )
        append_event(cursor, EventRecord(type="CASE_SUBMITTED", actor_type="user", case_id=case_id))
    connection.commit()
    return case_id


def _publish_revision(connection: psycopg.Connection, case_id: UUID) -> tuple[UUID, str]:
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
    connection.commit()
    return revision_id, content_hash


def test_the_view_shows_only_live_rows_of_this_case(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    other = seed_case(db)
    revision_id, content_hash = _publish_revision(db, case_id)
    other_revision, other_hash = _publish_revision(db, other)

    live_timer, spent_timer, foreign_timer = uuid7(), uuid7(), uuid7()
    pending_intent, consumed_intent = uuid7(), uuid7()
    active_grant, revoked_grant = uuid7(), uuid7()
    consent_id, revoked_consent = uuid7(), uuid7()
    intent_for_grant, intent_for_revoked = uuid7(), uuid7()

    with db.cursor() as cursor:
        event_id = append_event(
            cursor, EventRecord(type="SYNTHETIC_SEED", actor_type="system", case_id=case_id)
        )
        other_event = append_event(
            cursor, EventRecord(type="SYNTHETIC_SEED", actor_type="system", case_id=other)
        )
        cursor.execute(
            """
            INSERT INTO timer
              (id, case_id, kind, due_at, status, firing_idempotency_key)
            VALUES
              (%s, %s, 'DAY_14', now() + interval '1 day', 'armed', %s),
              (%s, %s, 'DAY_14', now() - interval '1 day', 'fired', %s),
              (%s, %s, 'DAY_14', now() + interval '1 day', 'armed', %s)
            """,
            (
                live_timer,
                case_id,
                f"timer-{live_timer}",
                spent_timer,
                case_id,
                f"timer-{spent_timer}",
                foreign_timer,
                other,
                f"timer-{foreign_timer}",
            ),
        )
        cursor.execute(
            """
            INSERT INTO outbox
              (id, logical_notification_id, case_id, kind, payload_ref, created_tx_event_id, status)
            VALUES
              (%s, %s, %s, 'informational', 'synthetic://pending', %s, 'pending'),
              (%s, %s, %s, 'informational', 'synthetic://delivered', %s, 'delivered'),
              (%s, %s, %s, 'informational', 'synthetic://foreign', %s, 'pending')
            """,
            (
                uuid7(),
                f"pending-{case_id}",
                case_id,
                event_id,
                uuid7(),
                f"delivered-{case_id}",
                case_id,
                event_id,
                uuid7(),
                f"pending-{other}",
                other,
                other_event,
            ),
        )
        cursor.execute(
            """
            INSERT INTO decision_intent
              (id, token_hash, idempotency_key, case_id, revision_id, content_hash, kind,
               subject_refs, shown_risks_ref, allowed_responses, expires_at, nonce, status)
            VALUES
              (%s, %s, %s, %s, %s, %s, 'UA', '{}', 'synthetic://risks/1', '[]',
               now() + interval '1 day', 'n1', 'pending'),
              (%s, %s, %s, %s, %s, %s, 'UA', '{}', 'synthetic://risks/1', '[]',
               now() + interval '1 day', 'n2', 'consumed')
            """,
            (
                pending_intent,
                f"{uuid7().hex}{uuid7().hex}",
                f"intent-{pending_intent}",
                case_id,
                revision_id,
                content_hash,
                consumed_intent,
                f"{uuid7().hex}{uuid7().hex}",
                f"intent-{consumed_intent}",
                case_id,
                revision_id,
                content_hash,
            ),
        )
        cursor.execute(
            """
            INSERT INTO decision_intent
              (id, token_hash, idempotency_key, case_id, revision_id, content_hash, kind,
               subject_refs, amount, currency, purpose, shown_risks_ref, allowed_responses,
               expires_at, nonce, status)
            VALUES
              (%s, %s, %s, %s, %s, %s, 'expense', '{}', 100, 'RUB',
               'синтетическая цель', 'synthetic://risks/1', '[]',
               now() + interval '1 day', 'n3', 'consumed'),
              (%s, %s, %s, %s, %s, %s, 'expense', '{}', 100, 'RUB',
               'синтетическая цель', 'synthetic://risks/1', '[]',
               now() + interval '1 day', 'n4', 'consumed')
            """,
            (
                intent_for_grant,
                f"{uuid7().hex}{uuid7().hex}",
                f"intent-{intent_for_grant}",
                case_id,
                revision_id,
                content_hash,
                intent_for_revoked,
                f"{uuid7().hex}{uuid7().hex}",
                f"intent-{intent_for_revoked}",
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
            VALUES
              (%s, %s, %s, %s, %s, 'расход', 'synthetic://risks/1', now()),
              (%s, %s, %s, %s, %s, 'расход', 'synthetic://risks/1', now())
            """,
            (
                consent_id,
                case_id,
                intent_for_grant,
                revision_id,
                content_hash,
                revoked_consent,
                case_id,
                intent_for_revoked,
                revision_id,
                content_hash,
            ),
        )
        cursor.execute(
            """
            INSERT INTO authority_grant
              (id, case_id, consent_id, scope_data, scope_purpose, status)
            VALUES
              (%s, %s, %s, '{}', 'живая цель', 'active'),
              (%s, %s, %s, '{}', 'отозванная цель', 'revoked')
            """,
            (active_grant, case_id, consent_id, revoked_grant, case_id, revoked_consent),
        )
        attempt_id = uuid7()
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
        other_attempt = uuid7()
        cursor.execute(
            """
            INSERT INTO gate_attempt
              (id, case_id, gate_type, mode, revision_id, content_hash,
               criteria_version, status)
            VALUES (%s, %s, 'TR', 'INITIAL', %s, %s, 'synthetic-v1', 'completed')
            """,
            (other_attempt, other, other_revision, other_hash),
        )
        cursor.execute(
            """
            INSERT INTO gate_record
              (id, gate_attempt_id, gate_type, mode, case_id, revision_id, content_hash,
               result, criteria_version)
            VALUES (%s, %s, 'TR', 'INITIAL', %s, %s, %s,
                    'TECH_REVIEW_RETURNED', 'synthetic-v1')
            """,
            (uuid7(), other_attempt, other, other_revision, other_hash),
        )
    db.commit()

    report = read_case(db, case_id)

    assert [kind for kind, _, status in report.active_timers] == ["DAY_14"]
    assert [status for _, _, status in report.active_timers] == ["armed"]
    assert [row[0] for row in report.pending_outbox] == [f"pending-{case_id}"]
    assert [row[0] for row in report.open_intents] == [pending_intent]
    assert [row[0] for row in report.active_grants] == [active_grant]
    assert [row[0] for row in report.gate_records] == ["TR"]
    text = render(report)
    assert "fired" not in text
    assert f"delivered-{case_id}" not in text
    assert str(consumed_intent) not in text
    assert "отозванная цель" not in text
    assert "TECH_REVIEW_RETURNED" not in text


def test_the_recent_event_window_says_when_it_is_truncated(db: psycopg.Connection) -> None:
    """A truncated list that looked complete would hide the event the operator needs."""
    case_id = seed_case(db)
    with db.cursor() as cursor:
        for index in range(RECENT_EVENTS):
            append_event(
                cursor,
                EventRecord(
                    type=f"SYNTHETIC_{index:02d}",
                    actor_type="system",
                    case_id=case_id,
                ),
            )
    db.commit()

    report = read_case(db, case_id)
    text = render(report)
    assert len(report.recent_events) == RECENT_EVENTS
    assert f"(most recent {RECENT_EVENTS}; the ledger holds more)" in text
    shown_types = {kind for _, kind, _, _ in report.recent_events}
    assert "CASE_SUBMITTED" not in shown_types

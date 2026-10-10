"""TB-09: the Consent/Authority Engine — issue once, consume once (T09, T06).

`17 v0.6` §4 and architecture §8.3 together say what a confirmation is: an
intent issued for a decision moment, and a consent created by consuming it with
every guard re-checked in the same transaction. These tests hold the domain half
of that to its word on a real PostgreSQL, including the parts that are supposed
to refuse.

The transport half — webhook secret, allowlisted account, private chat — is the
Telegram adapter's (TB-14…17) and is absent from the engine, so it is absent
here too: a test of a guard that does not exist would be a test of nothing.

Every value is synthetic (`22` §0.3).
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import psycopg
import pytest

from pls.consent_authority.engine import (
    DecisionIntentRejected,
    IntentNotPending,
    consume_decision_intent,
    issue_decision_intent,
    token_hash,
)
from pls.consent_authority.subject import SubjectRejected, subject_hash
from pls.ids import uuid7

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the consent engine tests",
)


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.rollback()
    connection.close()


def seed_case(
    db: psycopg.Connection, *, revision: bool = False
) -> tuple[UUID, UUID | None, str | None]:
    """One synthetic case, optionally with a published revision.

    Not terminal: terminality is `R78`'s precondition (`03 v2.2` §16.1) and the
    engine does not read it. Seeding a locked case would also fight the terminal
    guard for no reason — once `terminal_locked_at` is set, the revision cannot
    be attached at all.
    """
    case_id = uuid7()
    with db.cursor() as cursor:
        cursor.execute(
            "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
            " VALUES (%s, 'EVIDENCE_COLLECTION', 1, 'std', 'UTC')",
            (case_id,),
        )
        if not revision:
            db.commit()
            return case_id, None, None
        dossier_id, revision_id = uuid7(), uuid7()
        content_hash = f"{uuid7().hex}{uuid7().hex}"
        cursor.execute("INSERT INTO dossier (id, case_id) VALUES (%s, %s)", (dossier_id, case_id))
        cursor.execute(
            "INSERT INTO dossier_revision (id, dossier_id, revision_number, content_hash,"
            " materiality, published_at) VALUES (%s, %s, 1, %s, 'material', now())",
            (revision_id, dossier_id, content_hash),
        )
        # Attaching a revision advances the projection, and `14 v0.5` §3.1 makes
        # `case_version` strictly increase on any advance — the database enforces
        # it, so the fixture bumps it rather than fighting the guard.
        cursor.execute(
            "UPDATE case_record SET current_revision_id = %s, case_version = case_version + 1"
            " WHERE id = %s",
            (revision_id, case_id),
        )
    db.commit()
    return case_id, revision_id, content_hash


#: A fixed synthetic late answer, so `a_subject` is deterministic: the engine
#: recomputes the hash from the stored fields, and a helper that drifted between
#: calls would make every comparison here meaningless.
LATE_EVIDENCE_ID = UUID("01980000-0000-7000-8000-00000000009a")


def a_subject(old_case_id: UUID, late_evidence_id: UUID | None = None) -> dict[str, object]:
    """The twelve fields of `14 v0.5` §3.5.1, all in canonical form."""
    key = f"test/{old_case_id}/{{}}/{{}}"
    return {
        "baseline_difference_ref": key.format("a" * 64, "baseline-diff.md"),
        "baseline_difference_sha256": "a" * 64,
        "baseline_ref": key.format("b" * 64, "baseline.md"),
        "baseline_sha256": "b" * 64,
        "boundary_ground": "baseline_incomparable",
        "late_evidence_id": str(late_evidence_id or LATE_EVIDENCE_ID),
        "materials_ref": key.format("c" * 64, "materials.md"),
        "materials_sha256": "c" * 64,
        "new_question_ref": key.format("d" * 64, "question.md"),
        "new_question_sha256": "d" * 64,
        "old_case_id": str(old_case_id),
        "relation_type": "new_question",
    }


def issue(db: psycopg.Connection, case_id: UUID, **overrides: object):
    """Issue a linked-case intent. Callers pass the revision it is shown against.

    `14 v0.5` §3.5.1 makes that revision mandatory for this kind, so a helper
    that omitted it would only ever exercise the refusal.
    """
    payload: dict[str, object] = {
        "case_id": case_id,
        "kind": "linked_case",
        "subject_refs": a_subject(case_id),
        "shown_risks_ref": "synthetic://shown/1",
        "allowed_responses": ["confirm", "decline"],
        "idempotency_key": f"idem-{uuid7()}",
    }
    payload.update(overrides)
    return issue_decision_intent(db, **payload)  # type: ignore[arg-type]


def count(db: psycopg.Connection, sql: str, params: tuple[object, ...]) -> int:
    with db.cursor() as cursor:
        return cursor.execute(sql, params).fetchone()[0]  # type: ignore[index]


# --- issuing ----------------------------------------------------------------


def test_the_token_is_returned_once_and_only_its_hash_is_stored(db: psycopg.Connection) -> None:
    """Architecture §8.3: the row keeps a hash; the token lives in the reply only."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    issued = issue(db, case_id, revision_id=revision_id, content_hash=content_hash)

    with db.cursor() as cursor:
        stored, kind, digest = cursor.execute(
            "SELECT token_hash, kind, subject_hash FROM decision_intent WHERE id = %s",
            (issued.intent_id,),
        ).fetchone()
    assert stored == token_hash(issued.token)
    assert issued.token not in stored
    assert kind == "linked_case"
    assert digest == subject_hash(a_subject(case_id))

    # No column anywhere holds the token itself.
    with db.cursor() as cursor:
        assert (
            cursor.execute(
                "SELECT count(*) FROM decision_intent WHERE token_hash = %s", (issued.token,)
            ).fetchone()[0]
            == 0
        )


def test_two_issues_of_the_same_decision_get_different_tokens(db: psycopg.Connection) -> None:
    """A token is a one-time reference, so two intents cannot share one."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    bound = {"revision_id": revision_id, "content_hash": content_hash}
    first, second = issue(db, case_id, **bound), issue(db, case_id, **bound)
    assert first.token != second.token
    assert first.intent_id != second.intent_id


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"kind": "not_a_kind"}, "unknown kind"),
        ({"shown_risks_ref": ""}, "shown_risks_ref is mandatory"),
        ({"allowed_responses": []}, "allowed_responses is empty"),
    ],
)
def test_an_intent_that_cannot_be_answered_is_not_issued(
    db: psycopg.Connection, overrides: dict[str, object], expected: str
) -> None:
    """Each refusal is before the first write, so nothing is left behind."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    overrides = {"revision_id": revision_id, "content_hash": content_hash, **overrides}
    before = count(db, "SELECT count(*) FROM decision_intent WHERE case_id = %s", (case_id,))
    with pytest.raises(DecisionIntentRejected) as raised:
        issue(db, case_id, **overrides)
    assert expected in str(raised.value)
    assert (
        count(db, "SELECT count(*) FROM decision_intent WHERE case_id = %s", (case_id,)) == before
    )


def test_a_subject_outside_the_canonical_form_is_refused_at_issue(db: psycopg.Connection) -> None:
    """`14 v0.5` §3.5.1: refused and not repaired, before anything is written."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    subject = a_subject(case_id)
    subject["baseline_sha256"] = "B" * 64  # uppercase is a different value, not a variant

    with pytest.raises(SubjectRejected) as raised:
        issue(db, case_id, subject_refs=subject, revision_id=revision_id, content_hash=content_hash)
    assert "baseline_sha256" in str(raised.value)
    assert count(db, "SELECT count(*) FROM decision_intent WHERE case_id = %s", (case_id,)) == 0


def test_a_kind_without_a_defined_subject_cannot_carry_one(db: psycopg.Connection) -> None:
    """`PLS-083` defines the subject for one kind; hashing another would invent it."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    with pytest.raises(DecisionIntentRejected) as raised:
        issue(
            db,
            case_id,
            kind="expense",
            subject_refs=a_subject(case_id),
            revision_id=revision_id,
            content_hash=content_hash,
        )
    assert "has no defined subject" in str(raised.value)


# --- consuming --------------------------------------------------------------


def test_consuming_an_intent_creates_the_consent_that_carries_the_subject(
    db: psycopg.Connection,
) -> None:
    """The whole point: the consent says **what** was agreed to, not only who."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    issued = issue(db, case_id, revision_id=revision_id, content_hash=content_hash)

    outcome = consume_decision_intent(db, issued.token)

    assert outcome.replayed is False
    assert outcome.subject_hash == subject_hash(a_subject(case_id))
    with db.cursor() as cursor:
        status, consumed_at, outcome_ref = cursor.execute(
            "SELECT status, consumed_at, outcome_ref FROM decision_intent WHERE id = %s",
            (issued.intent_id,),
        ).fetchone()
        assert (status, consumed_at is not None) == ("consumed", True)
        assert outcome_ref == str(outcome.consent_id)

        consent = cursor.execute(
            "SELECT case_id, decision_intent_id, revision_id, content_hash, subject_hash,"
            " shown_risks_ref FROM consent WHERE id = %s",
            (outcome.consent_id,),
        ).fetchone()
    assert consent == (
        case_id,
        issued.intent_id,
        revision_id,
        content_hash,
        subject_hash(a_subject(case_id)),
        "synthetic://shown/1",
    )


def test_a_second_press_returns_the_first_outcome_and_creates_nothing(
    db: psycopg.Connection,
) -> None:
    """Architecture §8.4 row 1: the repeat is answered, not executed again."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    issued = issue(db, case_id, revision_id=revision_id, content_hash=content_hash)

    first = consume_decision_intent(db, issued.token)
    again = consume_decision_intent(db, issued.token)

    assert again.replayed is True
    assert (again.consent_id, again.intent_id, again.subject_hash) == (
        first.consent_id,
        first.intent_id,
        first.subject_hash,
    )
    assert count(db, "SELECT count(*) FROM consent WHERE case_id = %s", (case_id,)) == 1


def test_a_token_that_matches_nothing_is_not_a_confirmation(db: psycopg.Connection) -> None:
    """Architecture §8.4 row 7: a free-text yes has nothing to bind itself to."""
    with pytest.raises(DecisionIntentRejected) as raised:
        consume_decision_intent(db, "synthetic-token-that-was-never-issued")
    assert "resolves to nothing" in str(raised.value)


def test_an_expired_intent_is_marked_and_creates_no_consent(db: psycopg.Connection) -> None:
    """Delivery time does not replace server time (architecture §8.4 row 3)."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    issued = issue(
        db, case_id, revision_id=revision_id, content_hash=content_hash, ttl=timedelta(seconds=-1)
    )

    with pytest.raises(IntentNotPending) as raised:
        consume_decision_intent(db, issued.token)
    assert "expired" in str(raised.value)

    with db.cursor() as cursor:
        assert (
            cursor.execute(
                "SELECT status FROM decision_intent WHERE id = %s", (issued.intent_id,)
            ).fetchone()[0]
            == "expired"
        )
    assert count(db, "SELECT count(*) FROM consent WHERE case_id = %s", (case_id,)) == 0


def test_a_stale_revision_supersedes_instead_of_consuming(db: psycopg.Connection) -> None:
    """Architecture §8.4 row 2: the summary he saw is no longer the revision."""
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    issued = issue(db, case_id, revision_id=revision_id, content_hash=content_hash)

    # A newer revision is published and the case moves to it.
    with db.cursor() as cursor:
        newer = uuid7()
        dossier_id = cursor.execute(
            "SELECT id FROM dossier WHERE case_id = %s", (case_id,)
        ).fetchone()[0]
        cursor.execute(
            "INSERT INTO dossier_revision (id, dossier_id, revision_number, content_hash,"
            " materiality, published_at) VALUES (%s, %s, 2, %s, 'material', now())",
            (newer, dossier_id, f"{uuid7().hex}{uuid7().hex}"),
        )
        cursor.execute(
            "UPDATE case_record SET current_revision_id = %s, case_version = case_version + 1"
            " WHERE id = %s",
            (newer, case_id),
        )
    db.commit()

    with pytest.raises(IntentNotPending) as raised:
        consume_decision_intent(db, issued.token)
    assert "the case is on revision" in str(raised.value)
    assert count(db, "SELECT count(*) FROM consent WHERE case_id = %s", (case_id,)) == 0

    # §8.4 row 2 marks it `superseded`, and the mark survives the refusal: an
    # intent left at `pending` would be offered again by every later read.
    with db.cursor() as cursor:
        assert (
            cursor.execute(
                "SELECT status FROM decision_intent WHERE id = %s", (issued.intent_id,)
            ).fetchone()[0]
            == "superseded"
        )


def test_the_database_refuses_to_change_the_subject_of_an_issued_intent(
    db: psycopg.Connection,
) -> None:
    """The stored subject cannot drift, and it is the database that says so.

    I wrote this test expecting to tamper with `subject_refs` and watch the
    consume refuse. It cannot be tampered with: `pls_decision_intent_guard`
    treats every column except `status`, `consumed_at` and `outcome_ref` as
    immutable, so the UPDATE never lands. That is a stronger guarantee than the
    one I was reaching for, and it is asserted here as such.

    The engine's own recompute at consume therefore stays as the layer that does
    not depend on the trigger: a SUPERUSER can disable a trigger, and `17 v0.6`
    §4 requires every guard re-checked in the consuming transaction, not once at
    issue. Two independent mechanisms for one obligation, each with its own
    failure mode.
    """
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    issued = issue(db, case_id, revision_id=revision_id, content_hash=content_hash)
    tampered = a_subject(case_id)
    tampered["boundary_ground"] = "success_meaning_changed"

    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState) as raised:
        with db.cursor() as cursor:
            cursor.execute(
                "UPDATE decision_intent SET subject_refs = %s::jsonb WHERE id = %s",
                (json.dumps(tampered), issued.intent_id),
            )
    assert "immutable fields cannot change" in str(raised.value)
    db.rollback()

    # The intent is untouched and still consumes to the subject it was issued on.
    outcome = consume_decision_intent(db, issued.token)
    assert outcome.subject_hash == subject_hash(a_subject(case_id))


def test_a_linked_case_intent_without_a_revision_is_refused_at_issue(
    db: psycopg.Connection,
) -> None:
    """`14 v0.5` §3.5.1: no revision, no intent — and the refusal is at issue.

    This test replaces one I wrote the other way round, asserting that such an
    intent consumes with a null revision. That was wrong on the accepted norm:
    for `kind='linked_case'` §3.5.1 binds `consent.revision_id` to the old
    case's current revision and says plainly that issuing is refused when the
    case has none, «потому что подстановка значения в `NOT NULL` колонку
    сделала бы привязку фиктивной». The schema agrees — `consent.revision_id`
    is NOT NULL — so without this check the consume would fail at the end of
    its transaction, after the CAS, which is the worst place to find out.

    (The *other* decision, confirming an administrative dismissal, genuinely
    has no revision to bind to; that is the open blocker of the `PLS-084`
    proposal §3.2 and is untouched here.)
    """
    case_id, _, _ = seed_case(db)  # no published revision

    with pytest.raises(DecisionIntentRejected) as raised:
        issue(db, case_id)
    complaint = str(raised.value)
    assert "needs the revision it is shown against" in complaint
    assert "§3.5.1" in complaint
    assert count(db, "SELECT count(*) FROM decision_intent WHERE case_id = %s", (case_id,)) == 0


def test_an_expense_intent_without_its_terms_is_refused(db: psycopg.Connection) -> None:
    """`14 v0.5` §3 CHECK, refused before the INSERT so the caller sees why.

    `G10_EXPENSE_AUTHORIZED` wants the amount, the purpose and the risk
    confirmed individually (`03 v2.3` §5). An intent that names no amount asks
    "do you agree?" about nothing, and a 'yes' to it would still have produced
    a consent a grant could rest on.
    """
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    with pytest.raises(DecisionIntentRejected, match="an expense intent carries the amount"):
        issue_decision_intent(
            db,
            case_id=case_id,
            kind="expense",
            subject_refs={},
            shown_risks_ref="synthetic://shown/1",
            allowed_responses=["APPROVE"],
            idempotency_key=f"idem-{uuid7()}",
            revision_id=revision_id,
            content_hash=content_hash,
            currency="RUB",
            purpose="синтетическая цель",
        )
    db.rollback()
    assert _intent_count(db, case_id) == 0


def test_money_cannot_be_attached_to_a_kind_that_has_none(db: psycopg.Connection) -> None:
    """`17 v0.6` §4: a non-money consent «никогда не содержит денежного поля».

    The implication runs both ways, and this is the direction the database
    cannot catch: its CHECK only forces the fields to be present for
    `kind='expense'`, so money on an `action` intent would be stored and read
    later by `GrantAuthority` as terms that were confirmed.
    """
    case_id, revision_id, content_hash = seed_case(db, revision=True)
    with pytest.raises(DecisionIntentRejected, match="carries no money field"):
        issue_decision_intent(
            db,
            case_id=case_id,
            kind="action",
            subject_refs={},
            shown_risks_ref="synthetic://shown/1",
            allowed_responses=["APPROVE"],
            idempotency_key=f"idem-{uuid7()}",
            revision_id=revision_id,
            content_hash=content_hash,
            amount=Decimal("10.00"),
            currency="RUB",
            purpose="синтетическая цель",
        )
    db.rollback()
    assert _intent_count(db, case_id) == 0


def _intent_count(db: psycopg.Connection, case_id: UUID) -> int:
    return db.execute(  # type: ignore[index]
        "SELECT count(*) FROM decision_intent WHERE case_id = %s", (case_id,)
    ).fetchone()[0]

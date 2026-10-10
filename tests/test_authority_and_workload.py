"""TB-09: authority grants, expense requests and the `PLS-008` week (T09, T06, T02/I9).

Three things are asserted here, each against a real PostgreSQL.

* **Exact-bound.** A grant's money scope has to be the money the consent's own
  intent asked about, and an expense's terms have to be the grant's terms
  (`17 v0.6` §1.2, §4). Near misses are refused rather than rounded, because
  `PLS-009` confirms every expense individually.
* **One-time (invariant I9, owner TB-09 per `17 v0.6` §10).** The second
  expense on one confirmation is refused by the database — `expense.consent_id`
  is UNIQUE — so a worker writing SQL by hand is refused too (T04's premise).
* **The week.** Record 2 of journal `16 v1.5` ratifies the calendar ISO week in
  the case's timezone, so the key is computed from the case and the instant,
  and the five-hour limit of `PLS-008` is read off the aggregate rather than a
  counter.

Every value is synthetic (`22` §0.3).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import psycopg
import pytest

from pls.consent_authority.authority import (
    AuthorityRejected,
    ExpenseRejected,
    grant_authority,
    invalidate_grant,
    request_expense,
)
from pls.consent_authority.engine import consume_decision_intent, issue_decision_intent
from pls.consent_authority.workload import (
    WEEKLY_LIMIT_MINUTES,
    WorkloadRejected,
    iso_week_key,
    record_workload,
    workload_for_week,
)
from pls.ids import uuid7
from pls.state_machine.executive import expense_authority

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the authority and workload tests",
)

AMOUNT = Decimal("1200.00")
CURRENCY = "RUB"
PURPOSE = "синтетическая закупка доступа"
RISK = "синтетический риск: невозврат при отмене"
TERM = "синтетический срок: 3 дня"
ACTION_REF = "synthetic://action/1"

#: A fixed synthetic late answer, so the subject below is deterministic.
LATE_EVIDENCE_ID = UUID("01980000-0000-7000-8000-00000000009a")


def a_linked_case_subject(old_case_id: UUID) -> dict[str, object]:
    """The twelve fields of `14 v0.5` §3.5.1, needed only to issue such an intent."""
    key = f"test/{old_case_id}/{{}}/{{}}"
    return {
        "baseline_difference_ref": key.format("a" * 64, "baseline-diff.md"),
        "baseline_difference_sha256": "a" * 64,
        "baseline_ref": key.format("b" * 64, "baseline.md"),
        "baseline_sha256": "b" * 64,
        "boundary_ground": "baseline_incomparable",
        "late_evidence_id": str(LATE_EVIDENCE_ID),
        "materials_ref": key.format("c" * 64, "materials.md"),
        "materials_sha256": "c" * 64,
        "new_question_ref": key.format("d" * 64, "question.md"),
        "new_question_sha256": "d" * 64,
        "old_case_id": str(old_case_id),
        "relation_type": "new_question",
    }


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.rollback()
    connection.close()


def seed_case(db: psycopg.Connection, *, tz: str = "UTC") -> tuple[UUID, UUID, str]:
    """A case in `EXECUTION` with a published revision, which the consent needs.

    `consent` has a composite FK onto `dossier_revision(id, content_hash)`, so
    the revision an intent is shown against has to exist before a consent can
    rest on it. `EXECUTION` is where `03 v2.3` §8 строка 3 and §10.2 put
    expenses and load, so the fixture puts the case there even though neither
    module reads the state — a fixture that contradicted the rows it feeds
    would mislead the next reader.
    """
    case_id, dossier_id, revision_id = uuid7(), uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
    with db.cursor() as cursor:
        cursor.execute(
            "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
            " VALUES (%s, 'EXECUTION', 1, 'std', %s)",
            (case_id, tz),
        )
        cursor.execute("INSERT INTO dossier (id, case_id) VALUES (%s, %s)", (dossier_id, case_id))
        cursor.execute(
            "INSERT INTO dossier_revision (id, dossier_id, revision_number, content_hash,"
            " materiality, published_at) VALUES (%s, %s, 1, %s, 'material', now())",
            (revision_id, dossier_id, content_hash),
        )
        cursor.execute(
            "UPDATE case_record SET current_revision_id = %s, case_version = case_version + 1"
            " WHERE id = %s",
            (revision_id, case_id),
        )
    db.commit()
    return case_id, revision_id, content_hash


def a_consent(
    db: psycopg.Connection,
    case_id: UUID,
    revision_id: UUID,
    content_hash: str,
    *,
    kind: str = "expense",
    amount: Decimal | None = AMOUNT,
    currency: str | None = CURRENCY,
    purpose: str | None = PURPOSE,
) -> UUID:
    """Issue an intent of `kind` and consume it, which is the only way to a consent.

    Deliberately not an INSERT: the engine is what binds a consent to the
    revision and the terms, and a hand-written row would let these tests assert
    properties of a consent the system cannot actually produce.
    """
    issued = issue_decision_intent(
        db,
        case_id=case_id,
        kind=kind,
        subject_refs={},
        shown_risks_ref="synthetic://shown/expense/1",
        allowed_responses=["APPROVE", "DECLINE"],
        idempotency_key=f"idem-{uuid7()}",
        revision_id=revision_id,
        content_hash=content_hash,
        amount=amount,
        currency=currency,
        purpose=purpose,
    )
    return consume_decision_intent(db, issued.token).consent_id


def a_grant(db: psycopg.Connection, consent_id: UUID, **overrides: object):
    """A grant takes its consent and, optionally, an expiry — nothing else.

    The scope is read from the consent's intent, so there is no scope to pass.
    """
    return grant_authority(db, consent_id=consent_id, **overrides)  # type: ignore[arg-type]


def an_expense(db: psycopg.Connection, grant_id: UUID, **overrides: object):
    terms: dict[str, object] = {
        "request_amount": AMOUNT,
        "request_currency": CURRENCY,
        "request_purpose": PURPOSE,
        "request_action_ref": ACTION_REF,
        "request_risk": RISK,
        "request_term": TERM,
    }
    terms.update(overrides)
    return request_expense(db, grant_id=grant_id, **terms)  # type: ignore[arg-type]


# --- `GrantAuthority`: the scope is what was confirmed ----------------------


def test_a_grant_carries_the_case_and_terms_of_its_consent(db: psycopg.Connection) -> None:
    """The positive case, and the one assertion the composite FK cannot make.

    `case_id` is read from the consent, not taken from the caller, so a grant
    can never sit in a different case from the confirmation behind it.
    """
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)

    granted = a_grant(db, consent_id)

    assert granted.case_id == case_id
    row = db.execute(
        "SELECT case_id, consent_id, status, scope_amount, scope_currency, scope_purpose"
        " FROM authority_grant WHERE id = %s",
        (granted.grant_id,),
    ).fetchone()
    assert row == (case_id, consent_id, "active", AMOUNT, CURRENCY, PURPOSE)
    # The action dimensions are empty, because nothing confirmed them. A
    # `scope_action_ref` or `scope_addressee` written from a caller's argument
    # would be read back later as authority that had been agreed.
    assert db.execute(
        "SELECT scope_action_ref, scope_addressee, scope_data FROM authority_grant WHERE id = %s",
        (granted.grant_id,),
    ).fetchone() == (None, None, {})


@pytest.mark.parametrize(
    "kind",
    [
        "action",
        "UA",
        "gap",
        "extra_time",
        "review_stop",
        "closure_obligation",
        "decision_update",
        "linked_case",
    ],
)
def test_only_a_confirmed_subject_grounds_authority(db: psycopg.Connection, kind: str) -> None:
    """Every kind but `expense` is refused, including `linked_case`.

    An expense intent carries its subject field by field — amount, currency,
    purpose — so `GrantAuthority` can read what was confirmed. No other kind
    does: the subject of an *action* authority has no canonical form, and the
    one subject `PLS-083` defines is the launch of a linked case, not a
    permission to act. Without this a `linked_case` consent — a confirmation to
    open a new case — would ground a grant for something else entirely, with
    the scope supplied by whoever called.

    Refused rather than invented: opening these kinds needs a decision about
    what their subject is, which is not an implementation choice.
    """
    case_id, revision_id, content_hash = seed_case(db)
    subject = a_linked_case_subject(case_id) if kind == "linked_case" else {}
    issued = issue_decision_intent(
        db,
        case_id=case_id,
        kind=kind,
        subject_refs=subject,
        shown_risks_ref="synthetic://shown/1",
        allowed_responses=["APPROVE", "DECLINE"],
        idempotency_key=f"idem-{uuid7()}",
        revision_id=revision_id,
        content_hash=content_hash,
    )
    consent_id = consume_decision_intent(db, issued.token).consent_id

    with pytest.raises(AuthorityRejected, match="no accepted record"):
        a_grant(db, consent_id)

    db.rollback()
    assert _count(db, "authority_grant", consent_id) == 0


def test_one_confirmation_grounds_one_grant(db: psycopg.Connection) -> None:
    """T06: a repeat of the same input creates no second domain effect."""
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)

    first = a_grant(db, consent_id)
    again = a_grant(db, consent_id)

    assert again.grant_id == first.grant_id
    assert again.replayed and not first.replayed
    assert _count(db, "authority_grant", consent_id) == 1


def test_a_second_grant_on_other_terms_is_a_conflict(db: psycopg.Connection) -> None:
    """Not a repeat: `valid_until` is the one term a caller sets, so it can differ.

    `17 v0.6` §4 makes a changed parameter a new cycle — a new intent and a new
    consent — not a second grant on the same confirmation.
    """
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    first = a_grant(db, consent_id)

    with pytest.raises(AuthorityRejected, match="already grounds grant"):
        a_grant(db, consent_id, valid_until=datetime.now(UTC) + timedelta(days=1))

    db.rollback()
    assert _count(db, "authority_grant", consent_id) == 1
    assert (
        db.execute(
            "SELECT valid_until FROM authority_grant WHERE id = %s", (first.grant_id,)
        ).fetchone()[0]
        is None
    )


def test_a_grant_needs_a_consent_that_exists(db: psycopg.Connection) -> None:
    with pytest.raises(AuthorityRejected, match="no consent"):
        a_grant(db, uuid7())


def test_a_revocation_cannot_be_recorded_on_the_consent_it_revokes(
    db: psycopg.Connection,
) -> None:
    """A finding, asserted rather than worked around: the column has no writer.

    `14 v0.5` §3 gives `consent` the column `revoked_by_consent_id` and in the
    same row makes the table «Append-only; отзыв — новой записью». Those two
    sentences cannot both be satisfied: the revoking consent does not exist when
    the revoked one is inserted, and `trg_consent_append_only` refuses the UPDATE
    that would fill the column afterwards. So no accepted write path populates
    it, and the revoked-consent branch of `grant_authority` — like the one in
    `expense_authority`, which predates this module — is unreachable today.

    It is kept on both sides as defence in depth rather than deleted: if a path
    is ever added, a grant must not rest on a withdrawn confirmation. The gap
    itself is reported to Кирилл, because deciding how a revocation is linked
    (a settable column, a reverse reference on the revoking row, or a separate
    record) is a product decision, not an implementation choice.
    """
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    revoking = a_consent(
        db,
        case_id,
        revision_id,
        content_hash,
        kind="action",
        amount=None,
        currency=None,
        purpose=None,
    )

    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
        db.execute(
            "UPDATE consent SET revoked_by_consent_id = %s WHERE id = %s",
            (revoking, consent_id),
        )
    db.rollback()
    assert (
        db.execute(
            "SELECT revoked_by_consent_id FROM consent WHERE id = %s", (consent_id,)
        ).fetchone()[0]
        is None
    )
    # And with the column unset the grant is admitted, which is what makes the
    # gap a gap: nothing in the records distinguishes a live confirmation from a
    # withdrawn one.
    assert a_grant(db, consent_id).consent_id == consent_id


def test_the_database_refuses_to_widen_a_granted_scope(db: psycopg.Connection) -> None:
    """`14 v0.5` §3: only `status` is mutable, enforced by `trg_authority_grant_update`.

    This is the invariant that makes `invalidate_grant` the only mutation worth
    having: a scope cannot be edited even by hand-written SQL, so a changed
    parameter has nowhere to go but a new cycle.
    """
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    granted = a_grant(db, consent_id)

    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
        db.execute(
            "UPDATE authority_grant SET scope_amount = %s WHERE id = %s",
            (Decimal("99999.00"), granted.grant_id),
        )
    db.rollback()
    assert (
        db.execute(
            "SELECT scope_amount FROM authority_grant WHERE id = %s", (granted.grant_id,)
        ).fetchone()[0]
        == AMOUNT
    )


def test_a_grant_moves_out_of_active_once_and_not_back(db: psycopg.Connection) -> None:
    """A spent confirmation is not re-spent, so there is no route back to `active`."""
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    granted = a_grant(db, consent_id)

    invalidate_grant(db, granted.grant_id, status="consumed")
    assert (
        db.execute(
            "SELECT status FROM authority_grant WHERE id = %s", (granted.grant_id,)
        ).fetchone()[0]
        == "consumed"
    )

    with pytest.raises(AuthorityRejected, match="already consumed"):
        invalidate_grant(db, granted.grant_id, status="revoked")
    with pytest.raises(AuthorityRejected, match="never back into it"):
        invalidate_grant(db, granted.grant_id, status="active")


# --- `RequestExpense`: exact-bound and one-time (invariant I9) ---------------


def test_an_expense_within_the_grant_is_recorded_and_reads_as_authorised(
    db: psycopg.Connection,
) -> None:
    """The positive case, checked through the reader the resolver will use.

    `expense_authority` already existed for the negative limb of
    `G10_EXPENSE_AUTHORIZED` (`R74`'s closed reason names it). Asserting that
    it now says yes is what proves the writer and the reader agree about what
    an authorised expense looks like.
    """
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    granted = a_grant(db, consent_id)

    expense = an_expense(db, granted.grant_id)

    assert (expense.case_id, expense.consent_id) == (case_id, consent_id)
    with db.cursor() as cursor:
        verdict = expense_authority(cursor, case_id, expense.expense_id)
    assert verdict.expense_exists
    assert verdict.authorised_on_modelled_terms, verdict.reason


def test_one_confirmation_pays_for_exactly_one_expense(db: psycopg.Connection) -> None:
    """Invariant I9, one-time limb: the database refuses, not the function.

    `expense.consent_id` is UNIQUE (`14 v0.5` §3), so the second expense on the
    same confirmation is refused however it is written — which is what makes I9
    hold against the intra-process trust assumption of `14 v0.5` §12.
    """
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    granted = a_grant(db, consent_id)
    an_expense(db, granted.grant_id)

    with pytest.raises(psycopg.errors.UniqueViolation):
        an_expense(db, granted.grant_id)
    db.rollback()
    assert _count(db, "expense", consent_id) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"request_amount": Decimal("1199.99")},
        {"request_amount": Decimal("1200.01")},
        {"request_currency": "USD"},
        {"request_purpose": "другая цель"},
    ],
)
def test_an_expense_outside_the_grant_is_refused(
    db: psycopg.Connection, overrides: dict[str, object]
) -> None:
    """`PLS-009`: every expense individually, so one rouble under is still unauthorised."""
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    granted = a_grant(db, consent_id)

    with pytest.raises(ExpenseRejected, match="outside the scope"):
        an_expense(db, granted.grant_id, **overrides)

    db.rollback()
    assert _count(db, "expense", consent_id) == 0


@pytest.mark.parametrize(
    "blank",
    ["request_risk", "request_term", "request_purpose", "request_action_ref", "request_currency"],
)
def test_an_incomplete_expense_is_refused(db: psycopg.Connection, blank: str) -> None:
    """«Expense-поля полны» (`17 v0.6` §1.2): a blank satisfies NOT NULL and nothing else.

    `request_risk` is the field that matters most here: `G10` wants the risk
    confirmed, and an empty string would make that limb vacuous while every
    column constraint stayed green.
    """
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    granted = a_grant(db, consent_id)

    with pytest.raises(ExpenseRejected, match="is empty"):
        an_expense(db, granted.grant_id, **{blank: "   "})


def test_an_expense_needs_an_active_grant(db: psycopg.Connection) -> None:
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    granted = a_grant(db, consent_id)
    invalidate_grant(db, granted.grant_id, status="revoked")

    with pytest.raises(ExpenseRejected, match="is revoked, not active"):
        an_expense(db, granted.grant_id)


def test_an_expense_after_the_grant_lapsed_is_refused(db: psycopg.Connection) -> None:
    """`valid_until` is read against server time, not the caller's clock."""
    case_id, revision_id, content_hash = seed_case(db)
    consent_id = a_consent(db, case_id, revision_id, content_hash)
    granted = a_grant(db, consent_id, valid_until=datetime.now(UTC) - timedelta(minutes=1))

    with pytest.raises(ExpenseRejected, match="was valid until"):
        an_expense(db, granted.grant_id)


# --- `PLS-008`: the ISO week in the case's timezone -------------------------


def test_the_week_key_is_the_iso_week_of_the_cases_timezone(db: psycopg.Connection) -> None:
    """Record 2 of `16 v1.5`: ISO week (пн–вс) in the case's own zone.

    The instant chosen is a Sunday 23:30 UTC, which in `Asia/Vladivostok` is
    already Monday — the next ISO week. Two cases differing only in zone
    therefore file the same instant under different keys, which is exactly what
    "в timezone кейса" means and what a naive UTC key would get wrong.
    """
    utc_case, _, _ = seed_case(db, tz="UTC")
    east_case, _, _ = seed_case(db, tz="Asia/Vladivostok")
    sunday_late = datetime(2026, 10, 11, 23, 30, tzinfo=UTC)

    with db.cursor() as cursor:
        assert iso_week_key(sunday_late, "UTC", cursor) == "2026-W41"
        assert iso_week_key(sunday_late, "Asia/Vladivostok", cursor) == "2026-W42"

    west = record_workload(
        db,
        case_id=utc_case,
        reported_minutes=30,
        source_ref="synthetic://load/1",
        occurred_at=sunday_late,
    )
    east = record_workload(
        db,
        case_id=east_case,
        reported_minutes=30,
        source_ref="synthetic://load/1",
        occurred_at=sunday_late,
    )
    assert (west.week_key, east.week_key) == ("2026-W41", "2026-W42")


def test_an_iso_week_at_the_turn_of_the_year_keeps_its_own_year(
    db: psycopg.Connection,
) -> None:
    """`IYYY`, not `YYYY`: 1 January 2027 is a Friday, so it is still `2026-W53`.

    Formatting the key with the calendar year would file it under `2027-W53`,
    a week that does not exist, and the CHECK would accept it.
    """
    with db.cursor() as cursor:
        assert iso_week_key(datetime(2027, 1, 1, 12, tzinfo=UTC), "UTC", cursor) == ("2026-W53")


def test_the_week_aggregates_and_the_limit_is_reached_at_five_hours(
    db: psycopg.Connection,
) -> None:
    """`PLS-008` over the aggregate: the total is summed from the rows each time.

    And it is *reached* at exactly five hours, not exceeded: `03 v2.3` §10.2
    строка 1 reads «Учтено 5 часов», so the allowance is spent at equality.
    """
    case_id, _, _ = seed_case(db)
    monday = datetime(2026, 10, 12, 9, tzinfo=UTC)

    first = record_workload(
        db,
        case_id=case_id,
        reported_minutes=200,
        source_ref="synthetic://load/a",
        occurred_at=monday,
    )
    assert (first.reported_minutes, first.limit_reached, first.remaining_minutes) == (
        200,
        False,
        100,
    )

    second = record_workload(
        db,
        case_id=case_id,
        reported_minutes=100,
        source_ref="synthetic://load/b",
        occurred_at=monday + timedelta(days=2),
    )
    assert second.week_key == first.week_key
    assert second.reported_minutes == WEEKLY_LIMIT_MINUTES
    assert second.limit_reached
    assert second.remaining_minutes == 0


def test_the_next_week_starts_from_zero(db: psycopg.Connection) -> None:
    """A spent week does not spend the next one: the key is the whole of the scope."""
    case_id, _, _ = seed_case(db)
    monday = datetime(2026, 10, 12, 9, tzinfo=UTC)
    record_workload(
        db,
        case_id=case_id,
        reported_minutes=WEEKLY_LIMIT_MINUTES,
        source_ref="synthetic://load/a",
        occurred_at=monday,
    )

    after = record_workload(
        db,
        case_id=case_id,
        reported_minutes=10,
        source_ref="synthetic://load/b",
        occurred_at=monday + timedelta(days=7),
    )
    assert after.week_key == "2026-W43"
    assert (after.reported_minutes, after.limit_reached) == (10, False)


def test_an_excess_report_is_recorded_rather_than_lost(db: psycopg.Connection) -> None:
    """The ledger records the week that happened; the suspension is `R71`'s business.

    `03 v2.3` §10.2 строка 1 makes reaching the limit a trigger, not an error,
    and `workload_ledger` is append-only — a refused minute would be a minute
    the system no longer knows about. What the engine owes is the verdict, and
    `R71`–`R73` stay closed routes until their contracts exist.
    """
    case_id, _, _ = seed_case(db)
    monday = datetime(2026, 10, 12, 9, tzinfo=UTC)

    verdict = record_workload(
        db,
        case_id=case_id,
        reported_minutes=WEEKLY_LIMIT_MINUTES + 45,
        source_ref="synthetic://load/long",
        occurred_at=monday,
    )

    assert verdict.limit_reached
    assert verdict.reported_minutes == WEEKLY_LIMIT_MINUTES + 45
    with db.cursor() as cursor:
        assert workload_for_week(cursor, case_id, verdict.week_key) == verdict


def test_one_cases_load_is_not_anothers(db: psycopg.Connection) -> None:
    """The aggregate is per case: `PLS-008` limits the user's load per case ledger."""
    first, _, _ = seed_case(db)
    second, _, _ = seed_case(db)
    monday = datetime(2026, 10, 12, 9, tzinfo=UTC)
    record_workload(
        db,
        case_id=first,
        reported_minutes=WEEKLY_LIMIT_MINUTES,
        source_ref="synthetic://load/a",
        occurred_at=monday,
    )

    verdict = record_workload(
        db,
        case_id=second,
        reported_minutes=15,
        source_ref="synthetic://load/b",
        occurred_at=monday,
    )
    assert (verdict.reported_minutes, verdict.limit_reached) == (15, False)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"reported_minutes": -1}, "is negative"),
        ({"source_ref": "   "}, "source_ref is empty"),
    ],
)
def test_a_report_that_says_nothing_is_refused(
    db: psycopg.Connection, kwargs: dict[str, object], message: str
) -> None:
    case_id, _, _ = seed_case(db)
    terms: dict[str, object] = {
        "case_id": case_id,
        "reported_minutes": 10,
        "source_ref": "synthetic://load/a",
    }
    terms.update(kwargs)
    with pytest.raises(WorkloadRejected, match=message):
        record_workload(db, **terms)  # type: ignore[arg-type]

    db.rollback()
    assert (
        db.execute(
            "SELECT count(*) FROM workload_ledger WHERE case_id = %s", (case_id,)
        ).fetchone()[0]
        == 0
    )


def test_load_is_reported_against_a_case_that_exists(db: psycopg.Connection) -> None:
    with pytest.raises(WorkloadRejected, match="no case"):
        record_workload(db, case_id=uuid7(), reported_minutes=10, source_ref="synthetic://load/a")


def test_the_database_refuses_to_rewrite_a_reported_week(db: psycopg.Connection) -> None:
    """`14 v0.5` §3: `workload_ledger` is append-only, so the past is not edited.

    Without this the limit would be enforceable only against a cooperative
    writer: five hours reported and then quietly reduced is five hours spent.
    """
    case_id, _, _ = seed_case(db)
    monday = datetime(2026, 10, 12, 9, tzinfo=UTC)
    record_workload(
        db,
        case_id=case_id,
        reported_minutes=WEEKLY_LIMIT_MINUTES,
        source_ref="synthetic://load/a",
        occurred_at=monday,
    )

    for statement, params in (
        ("UPDATE workload_ledger SET reported_minutes = 1 WHERE case_id = %s", (case_id,)),
        ("DELETE FROM workload_ledger WHERE case_id = %s", (case_id,)),
    ):
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            db.execute(statement, params)
        db.rollback()

    with db.cursor() as cursor:
        assert workload_for_week(cursor, case_id, "2026-W42").reported_minutes == (
            WEEKLY_LIMIT_MINUTES
        )


def _count(db: psycopg.Connection, table: str, consent_id: UUID) -> int:
    return db.execute(  # type: ignore[index]
        f"SELECT count(*) FROM {table} WHERE consent_id = %s", (consent_id,)
    ).fetchone()[0]

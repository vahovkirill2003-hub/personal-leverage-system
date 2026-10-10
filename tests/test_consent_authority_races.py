"""TB-09: the three races, reproduced with two real connections each.

Each test here was a defect first. The pattern is the one `test_transition_protocol`
already uses for T05: two connections, a `Barrier` so both are inside their
transaction before either commits, and an assertion about the **rows** rather
than about the return values — a race that leaves two grants behind has not been
fixed by a function that happens to return the same object twice.

The serialisation points are existing rows, not new constraints:

* `grant_authority` locks the `consent` row it is about to ground a grant on;
* `consume_decision_intent` locks the `case_record` row before it reads the
  case's current revision, and holds it until the consent is written;
* `request_expense` takes the `authority_grant` row `FOR UPDATE`, which is the
  row `invalidate_grant` updates.

Every value is synthetic (`22` §0.3).
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import UUID

import psycopg
import pytest

from pls.consent_authority.authority import (
    AuthorityRejected,
    ExpenseRejected,
    grant_authority,
    request_expense,
)
from pls.consent_authority.engine import (
    IntentNotPending,
    consume_decision_intent,
    issue_decision_intent,
)
from pls.ids import uuid7

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the TB-09 race tests",
)

AMOUNT = Decimal("1200.00")
CURRENCY = "RUB"
PURPOSE = "синтетическая закупка доступа"


def _seed_case(connection: psycopg.Connection, *, tz: str = "UTC") -> tuple[UUID, UUID, str]:
    case_id, dossier_id, revision_id = uuid7(), uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
    with connection.cursor() as cursor:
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
    connection.commit()
    return case_id, revision_id, content_hash


def _an_expense_consent(
    connection: psycopg.Connection, case_id: UUID, revision_id: UUID, content_hash: str
) -> UUID:
    issued = issue_decision_intent(
        connection,
        case_id=case_id,
        kind="expense",
        subject_refs={},
        shown_risks_ref="synthetic://shown/expense/1",
        allowed_responses=["APPROVE", "DECLINE"],
        idempotency_key=f"idem-{uuid7()}",
        revision_id=revision_id,
        content_hash=content_hash,
        amount=AMOUNT,
        currency=CURRENCY,
        purpose=PURPOSE,
    )
    return consume_decision_intent(connection, issued.token).consent_id


def _count(url: str, sql: str, params: tuple[object, ...]) -> int:
    connection = psycopg.connect(url)
    try:
        return connection.execute(sql, params).fetchone()[0]
    finally:
        connection.close()


# --- 1. two `grant_authority` calls on one consent --------------------------


def test_two_concurrent_grants_on_one_consent_produce_one_grant(
    migrated_database: str,
) -> None:
    """Identical terms: one row, and the loser gets the winner's outcome.

    Before the consent row was locked both callers read "no grant yet" and both
    inserted, so one confirmation carried two authorities. The lock makes the
    second wait and then take the idempotent path.
    """
    setup = psycopg.connect(migrated_database)
    case_id, revision_id, content_hash = _seed_case(setup)
    consent_id = _an_expense_consent(setup, case_id, revision_id, content_hash)
    setup.close()

    barrier = Barrier(2)

    def attempt(_: int) -> tuple[str, UUID | None]:
        connection = psycopg.connect(migrated_database)
        try:
            barrier.wait(timeout=10)
            granted = grant_authority(connection, consent_id=consent_id)
            return ("replayed" if granted.replayed else "created", granted.grant_id)
        except AuthorityRejected:
            return ("conflict", None)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, (0, 1)))

    assert sorted(outcome for outcome, _ in results) == ["created", "replayed"]
    assert len({grant_id for _, grant_id in results}) == 1
    assert (
        _count(
            migrated_database,
            "SELECT count(*) FROM authority_grant WHERE consent_id = %s",
            (consent_id,),
        )
        == 1
    )


def test_two_concurrent_grants_on_other_terms_leave_one_grant(
    migrated_database: str,
) -> None:
    """Different `valid_until`: one is created, the other is a conflict.

    Which one wins is not asserted — both orders are legitimate outcomes of a
    race. What is asserted is that exactly one grant exists afterwards and that
    the loser was told, rather than silently adding a second authority.
    """
    setup = psycopg.connect(migrated_database)
    case_id, revision_id, content_hash = _seed_case(setup)
    consent_id = _an_expense_consent(setup, case_id, revision_id, content_hash)
    setup.close()

    barrier = Barrier(2)
    expiries = (None, datetime.now(UTC) + timedelta(days=1))

    def attempt(valid_until: datetime | None) -> str:
        connection = psycopg.connect(migrated_database)
        try:
            barrier.wait(timeout=10)
            grant_authority(connection, consent_id=consent_id, valid_until=valid_until)
            return "created"
        except AuthorityRejected:
            return "conflict"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(attempt, expiries))

    assert results == ["conflict", "created"]
    assert (
        _count(
            migrated_database,
            "SELECT count(*) FROM authority_grant WHERE consent_id = %s",
            (consent_id,),
        )
        == 1
    )


# --- 2. a consume against a case that is being moved ------------------------


def test_a_consume_racing_a_new_revision_does_not_create_a_stale_consent(
    migrated_database: str,
) -> None:
    """`19` §1.3 across a race: the freshness check and the consent are one step.

    Forced, not hoped for. Connection A performs what `PublishRevision` does to
    the case — insert the next `dossier_revision` and move `current_revision_id`
    — and holds the transaction open, so the publication is in flight and
    uncommitted while `consume_decision_intent` runs on connection B. A barrier
    proved nothing here: either order is legitimate, so the test could only
    fail if the forbidden outcome happened to occur, and with no lock at all it
    passed three times out of three.

    With the case row locked before its revision is read, B waits for A, then
    sees the newer revision and supersedes the intent. Without the lock B reads
    its own snapshot, finds the revision it was issued on still current, and
    writes a consent claiming a revision was shown that the case had already
    left — which is precisely what `19` §1.3 exists to prevent, and what the
    assertions below forbid.
    """
    setup = psycopg.connect(migrated_database)
    case_id, revision_id, content_hash = _seed_case(setup)
    issued = issue_decision_intent(
        setup,
        case_id=case_id,
        kind="expense",
        subject_refs={},
        shown_risks_ref="synthetic://shown/expense/1",
        allowed_responses=["APPROVE", "DECLINE"],
        idempotency_key=f"idem-{uuid7()}",
        revision_id=revision_id,
        content_hash=content_hash,
        amount=AMOUNT,
        currency=CURRENCY,
        purpose=PURPOSE,
    )
    setup.commit()
    dossier_id = setup.execute("SELECT id FROM dossier WHERE case_id = %s", (case_id,)).fetchone()[
        0
    ]
    setup.close()

    def consume() -> str:
        connection = psycopg.connect(migrated_database)
        try:
            consume_decision_intent(connection, issued.token)
            return "consumed"
        except IntentNotPending:
            return "superseded"
        finally:
            connection.close()

    next_revision = uuid7()
    publisher = psycopg.connect(migrated_database)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with publisher.transaction():
                publisher.execute(
                    "INSERT INTO dossier_revision (id, dossier_id, revision_number,"
                    " content_hash, materiality, published_at)"
                    " VALUES (%s, %s, 2, %s, 'material', now())",
                    (next_revision, dossier_id, f"{uuid7().hex}{uuid7().hex}"),
                )
                publisher.execute(
                    "UPDATE case_record SET current_revision_id = %s,"
                    " case_version = case_version + 1 WHERE id = %s",
                    (next_revision, case_id),
                )
                consumer = pool.submit(consume)
                _wait_until_blocked(migrated_database, time.monotonic() + 3)
            # The publication commits here, when the `with` block exits.
            outcome = consumer.result(timeout=20)
    finally:
        publisher.close()

    verify = psycopg.connect(migrated_database)
    try:
        current = verify.execute(
            "SELECT current_revision_id FROM case_record WHERE id = %s", (case_id,)
        ).fetchone()[0]
        consents = verify.execute(
            "SELECT revision_id FROM consent WHERE decision_intent_id = %s",
            (issued.intent_id,),
        ).fetchall()
        status = verify.execute(
            "SELECT status FROM decision_intent WHERE id = %s", (issued.intent_id,)
        ).fetchone()[0]
    finally:
        verify.close()

    assert current == next_revision
    assert (outcome, consents, status) == ("superseded", [], "superseded")


def test_a_consent_cannot_be_bound_to_another_cases_revision(
    migrated_database: str,
) -> None:
    """Ownership, which neither the composite FK nor the freshness check covers.

    `consent`'s FK is on the pair `(revision_id, content_hash)`, so a revision
    belonging to a different case satisfies it, and `case_record`
    `current_revision_id` is a plain FK onto `dossier_revision` with no
    case-scoping either. The two checks therefore have a gap between them: a
    foreign revision that is *also* the value sitting in this case's
    `current_revision_id` passes the equality test, and only the owning dossier
    distinguishes it.

    That projection value is seeded here directly, because no accepted command
    produces it — which is the point. The check costs one join and is what keeps
    a corrupt or mis-set projection from turning into a consent that claims
    another case's revision was shown.
    """
    connection = psycopg.connect(migrated_database)
    try:
        case_id, _, _ = _seed_case(connection)
        other_case, other_revision, other_hash = _seed_case(connection)
        connection.execute(
            "UPDATE case_record SET current_revision_id = %s,"
            " case_version = case_version + 1 WHERE id = %s",
            (other_revision, case_id),
        )
        connection.commit()

        issued = issue_decision_intent(
            connection,
            case_id=case_id,
            kind="expense",
            subject_refs={},
            shown_risks_ref="synthetic://shown/expense/1",
            allowed_responses=["APPROVE"],
            idempotency_key=f"idem-{uuid7()}",
            revision_id=other_revision,
            content_hash=other_hash,
            amount=AMOUNT,
            currency=CURRENCY,
            purpose=PURPOSE,
        )

        with pytest.raises(IntentNotPending, match="belongs to case"):
            consume_decision_intent(connection, issued.token)

        assert (
            connection.execute(
                "SELECT count(*) FROM consent WHERE decision_intent_id = %s",
                (issued.intent_id,),
            ).fetchone()[0]
            == 0
        )
        assert other_case != case_id
    finally:
        connection.close()


def test_an_intent_without_a_revision_is_superseded_once_the_case_has_one(
    migrated_database: str,
) -> None:
    """Exact equality includes NULL: "both unset" is equal, "one unset" is not.

    A case that has since published its **first** revision has moved on exactly
    as much as one that published its second. Treating the unset side as
    "nothing to compare" consumed such an intent against the newer revision,
    and the consent then claimed a revision had been shown that had not existed
    when the question was put.
    """
    connection = psycopg.connect(migrated_database)
    try:
        case_id = uuid7()
        connection.execute(
            "INSERT INTO case_record (id, current_state, case_version, depth_level,"
            " timezone) VALUES (%s, 'EXECUTION', 1, 'std', 'UTC')",
            (case_id,),
        )
        connection.commit()
        issued = issue_decision_intent(
            connection,
            case_id=case_id,
            kind="expense",
            subject_refs={},
            shown_risks_ref="synthetic://shown/expense/1",
            allowed_responses=["APPROVE"],
            idempotency_key=f"idem-{uuid7()}",
            amount=AMOUNT,
            currency=CURRENCY,
            purpose=PURPOSE,
        )
        dossier_id, revision_id = uuid7(), uuid7()
        connection.execute(
            "INSERT INTO dossier (id, case_id) VALUES (%s, %s)", (dossier_id, case_id)
        )
        connection.execute(
            "INSERT INTO dossier_revision (id, dossier_id, revision_number, content_hash,"
            " materiality, published_at) VALUES (%s, %s, 1, %s, 'material', now())",
            (revision_id, dossier_id, f"{uuid7().hex}{uuid7().hex}"),
        )
        connection.execute(
            "UPDATE case_record SET current_revision_id = %s, case_version = case_version + 1"
            " WHERE id = %s",
            (revision_id, case_id),
        )
        connection.commit()

        with pytest.raises(IntentNotPending, match="is on revision"):
            consume_decision_intent(connection, issued.token)

        assert (
            connection.execute(
                "SELECT status FROM decision_intent WHERE id = %s", (issued.intent_id,)
            ).fetchone()[0]
            == "superseded"
        )
    finally:
        connection.close()


# --- 3. an expense racing the invalidation of its grant ---------------------


def _wait_until_blocked(url: str, deadline: float) -> bool:
    """Wait until some backend is blocked on a lock, or the deadline passes.

    Polled rather than slept through, and the result is not what the assertions
    rest on: if nothing ever blocks — which is what the absence of the lock
    looks like — the test proceeds and the row assertions below are what fail.
    """
    watcher = psycopg.connect(url, autocommit=True)
    try:
        while time.monotonic() < deadline:
            blocked = watcher.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
            ).fetchone()[0]
            if blocked:
                return True
            time.sleep(0.02)
        return False
    finally:
        watcher.close()


def test_an_expense_does_not_land_after_its_grant_is_invalidated(
    migrated_database: str,
) -> None:
    """An invalidation in flight must win over a request that started before it.

    The interleaving is forced rather than hoped for: connection A issues the
    very `UPDATE … WHERE id = %s AND status = 'active'` that `invalidate_grant`
    issues and holds the transaction open, so the revocation is in flight and
    uncommitted while `request_expense` runs on connection B. Leaving it to a
    barrier proved nothing — the window between B's read of the status and its
    INSERT is too narrow to hit by luck, and the test passed with no lock at
    all.

    The statement is `invalidate_grant`'s own, down to the `AND status =
    'active'` guard; the function's behaviour on its own is covered by
    `test_a_grant_moves_out_of_active_once_and_not_back`. What cannot be done
    through the function here is hold its transaction open, which is the whole
    point of the reproduction.

    With the `FOR UPDATE` on the grant row, B blocks until A commits and then
    reads `revoked`, so it refuses. Without it, B reads `active` from its own
    snapshot and records an expense against authority that has just been
    withdrawn — which is the combination asserted against below.
    """
    setup = psycopg.connect(migrated_database)
    case_id, revision_id, content_hash = _seed_case(setup)
    consent_id = _an_expense_consent(setup, case_id, revision_id, content_hash)
    granted = grant_authority(setup, consent_id=consent_id)
    setup.commit()
    setup.close()

    def spend() -> str:
        connection = psycopg.connect(migrated_database)
        try:
            request_expense(
                connection,
                grant_id=granted.grant_id,
                request_amount=AMOUNT,
                request_currency=CURRENCY,
                request_purpose=PURPOSE,
                request_action_ref="synthetic://action/1",
                request_risk="синтетический риск",
                request_term="синтетический срок",
            )
            return "spent"
        except ExpenseRejected:
            return "refused"
        finally:
            connection.close()

    revoker = psycopg.connect(migrated_database)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with revoker.transaction():
                revoker.execute(
                    "UPDATE authority_grant SET status = 'revoked' WHERE id = %s"
                    " AND status = 'active'",
                    (granted.grant_id,),
                )
                spender = pool.submit(spend)
                _wait_until_blocked(migrated_database, time.monotonic() + 3)
            # The revocation is committed here, when the `with` block exits.
            outcome = spender.result(timeout=20)
    finally:
        revoker.close()

    verify = psycopg.connect(migrated_database)
    try:
        expenses = verify.execute(
            "SELECT count(*) FROM expense WHERE authorization_grant_id = %s",
            (granted.grant_id,),
        ).fetchone()[0]
        status = verify.execute(
            "SELECT status FROM authority_grant WHERE id = %s", (granted.grant_id,)
        ).fetchone()[0]
    finally:
        verify.close()

    assert status == "revoked"
    assert (outcome, expenses) == ("refused", 0)

"""TB-10: a timer is claimed once, under a lease (T05 «двойной timer claim», T07).

`17 v0.6` §1.2: `FireTimer` — «claim по lease; firing_idempotency_key». The
race tests do not rely on a barrier happening to overlap two statements: the
first claimer holds its row lock in an open transaction, the second is observed
waiting on that lock in `pg_stat_activity`, and only then does the first commit
or roll back. Both interleavings are therefore exercised every run.

Every value is synthetic (`22` §0.3).
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7
from pls.time_budget.timers import TimerRejected, claim_timer

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the timer claim tests",
)

LEASE = timedelta(minutes=2)


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.rollback()
    connection.close()


def seed_timer(
    db: psycopg.Connection,
    *,
    due_in: timedelta = timedelta(minutes=-1),
    status: str = "armed",
    claimed_ago: timedelta | None = None,
    lease: timedelta | None = None,
    commit: bool = True,
) -> UUID:
    case_id = uuid7()
    db.execute(
        "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
        " VALUES (%s, 'CLARIFICATION', 1, 'std', 'UTC')",
        (case_id,),
    )
    timer_id = uuid7()
    db.execute(
        "INSERT INTO timer (id, case_id, kind, due_at, status, last_claim_at, claim_lease,"
        " firing_idempotency_key)"
        " VALUES (%s, %s, 'reminder_24h', now() + %s, %s,"
        " now() - %s::interval, %s, %s)",
        (timer_id, case_id, due_in, status, claimed_ago, lease, f"synthetic:{timer_id}"),
    )
    if commit:
        db.commit()
    return timer_id


def timer_row(url: str, timer_id: UUID) -> tuple[str, object, object]:
    with psycopg.connect(url) as connection:
        return connection.execute(
            "SELECT status, last_claim_at, claim_lease FROM timer WHERE id = %s", (timer_id,)
        ).fetchone()


def test_a_due_armed_timer_is_claimed_with_its_lease(db: psycopg.Connection) -> None:
    timer_id = seed_timer(db)
    claim = claim_timer(db, timer_id, lease=LEASE)
    assert claim is not None
    assert (claim.timer_id, claim.kind, claim.lease) == (timer_id, "reminder_24h", LEASE)
    assert claim.lease_expires_at == claim.claimed_at + LEASE
    status, last_claim_at, claim_lease = db.execute(
        "SELECT status, last_claim_at, claim_lease FROM timer WHERE id = %s", (timer_id,)
    ).fetchone()
    assert (status, last_claim_at, claim_lease) == ("claimed", claim.claimed_at, LEASE)


def test_a_timer_not_yet_due_is_not_claimed(db: psycopg.Connection) -> None:
    timer_id = seed_timer(db, due_in=timedelta(minutes=5))
    assert claim_timer(db, timer_id) is None
    assert db.execute("SELECT status FROM timer WHERE id = %s", (timer_id,)).fetchone() == (
        "armed",
    )


@pytest.mark.parametrize("status", ["fired", "cancelled"])
def test_a_finished_timer_is_not_claimed(db: psycopg.Connection, status: str) -> None:
    assert claim_timer(db, seed_timer(db, status=status)) is None


def test_a_live_lease_protects_the_claim(db: psycopg.Connection) -> None:
    timer_id = seed_timer(db, status="claimed", claimed_ago=timedelta(minutes=1), lease=LEASE)
    assert claim_timer(db, timer_id) is None


def test_an_expired_lease_is_claimed_again(db: psycopg.Connection) -> None:
    """A dead scheduler must not strand the deadline."""
    timer_id = seed_timer(db, status="claimed", claimed_ago=timedelta(minutes=3), lease=LEASE)
    claim = claim_timer(db, timer_id, lease=LEASE)
    assert claim is not None
    assert claim.lease_expires_at > db.execute("SELECT now()").fetchone()[0]


def test_a_lease_ending_exactly_now_has_expired(db: psycopg.Connection) -> None:
    """Seeded and claimed in one transaction, so both read the same `now()`."""
    timer_id = seed_timer(db, status="claimed", claimed_ago=LEASE, lease=LEASE, commit=False)
    assert claim_timer(db, timer_id) is not None


def test_a_claim_without_a_recorded_lease_is_not_a_protection(db: psycopg.Connection) -> None:
    assert claim_timer(db, seed_timer(db, status="claimed")) is not None


def test_an_unknown_timer_is_not_claimed(db: psycopg.Connection) -> None:
    assert claim_timer(db, uuid7()) is None


@pytest.mark.parametrize("lease", [timedelta(0), timedelta(seconds=-1)])
def test_a_lease_must_be_positive(db: psycopg.Connection, lease: timedelta) -> None:
    with pytest.raises(TimerRejected):
        claim_timer(db, seed_timer(db), lease=lease)


def test_the_scheduler_role_can_claim(db: psycopg.Connection) -> None:
    """`14 v0.5` §12: `pls_scheduler` updates exactly the claim columns."""
    timer_id = seed_timer(db)
    db.execute("SET ROLE pls_scheduler")
    try:
        assert claim_timer(db, timer_id) is not None
    finally:
        db.execute("RESET ROLE")


def _wait_until_blocked(observer: psycopg.Connection, pid: int) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = observer.execute(
            "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone()
        if row is not None and row[0] == "Lock":
            return
        time.sleep(0.02)
    raise AssertionError("the second claimer never waited on the first one's lock")


@pytest.mark.parametrize("first_commits", [True, False], ids=["commit", "rollback"])
def test_a_second_claimer_waits_and_then_sees_the_first_outcome(
    migrated_database: str, first_commits: bool
) -> None:
    """Commit: the loser gets nothing. Rollback: the waiter takes the timer."""
    setup = psycopg.connect(migrated_database)
    timer_id = seed_timer(setup)
    setup.close()

    first = psycopg.connect(migrated_database)
    second = psycopg.connect(migrated_database, autocommit=True)
    observer = psycopg.connect(migrated_database, autocommit=True)
    try:
        transaction = first.transaction()
        transaction.__enter__()
        assert claim_timer(first, timer_id) is not None

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(claim_timer, second, timer_id)
            _wait_until_blocked(observer, second.info.backend_pid)
            if first_commits:
                transaction.__exit__(None, None, None)
            else:
                transaction.__exit__(RuntimeError, RuntimeError("abandon"), None)
            outcome = pending.result(timeout=10)

        assert (outcome is None) is first_commits
        assert timer_row(migrated_database, timer_id)[0] == "claimed"
    finally:
        for connection in (first, second, observer):
            connection.close()


def test_four_concurrent_claimers_produce_one_claim(migrated_database: str) -> None:
    setup = psycopg.connect(migrated_database)
    timer_id = seed_timer(setup)
    setup.close()

    barrier = Barrier(4)

    def attempt(_: int) -> bool:
        connection = psycopg.connect(migrated_database)
        try:
            barrier.wait(timeout=10)
            return claim_timer(connection, timer_id) is not None
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(4)))

    assert results.count(True) == 1

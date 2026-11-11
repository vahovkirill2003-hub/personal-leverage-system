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
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7
from pls.time_budget.timers import (
    TimerRejected,
    arm_day_14_timer,
    claim_timer,
    due_timers,
    fire_claimed_timer,
    within_timebox,
)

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
    kind: str = "reminder_24h",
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
        " VALUES (%s, %s, %s, now() + %s, %s,"
        " now() - %s::interval, %s, %s)",
        (timer_id, case_id, kind, due_in, status, claimed_ago, lease, f"synthetic:{timer_id}"),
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


# --- part 2: the overdue scan and the firing --------------------------------


def test_the_scan_reads_only_the_stored_due_at(db: psycopg.Connection) -> None:
    """Due armed and lapsed claims are found, oldest first; nothing else is."""
    late = seed_timer(db, due_in=timedelta(days=-3))
    lapsed = seed_timer(db, status="claimed", claimed_ago=timedelta(minutes=3), lease=LEASE)
    recent = seed_timer(db, due_in=timedelta(seconds=-1))
    excluded = {
        seed_timer(db, due_in=timedelta(minutes=5)),
        seed_timer(db, status="fired"),
        seed_timer(db, status="cancelled"),
        seed_timer(db, status="claimed", claimed_ago=timedelta(minutes=1), lease=LEASE),
    }
    with db.cursor() as cursor:
        found = due_timers(cursor, limit=1000)
    ours = [timer_id for timer_id in found if timer_id in {late, lapsed, recent} | excluded]
    assert ours == [late, lapsed, recent]


def test_the_scan_honours_its_limit(db: psycopg.Connection) -> None:
    seed_timer(db)
    seed_timer(db)
    with db.cursor() as cursor:
        assert len(due_timers(cursor, limit=1)) == 1
        with pytest.raises(TimerRejected):
            due_timers(cursor, limit=0)


def _events(db: psycopg.Connection, timer_id: UUID) -> list[tuple[object, ...]]:
    return db.execute(
        "SELECT e.type, e.actor_type, e.case_id, e.occurred_at, t.due_at, t.case_id"
        " FROM event e JOIN timer t ON e.actor_id = t.firing_idempotency_key"
        " WHERE t.id = %s",
        (timer_id,),
    ).fetchall()


def test_a_missed_deadline_fires_once_with_its_own_due_at(db: psycopg.Connection) -> None:
    """Three days down: the event still occurred at the deadline (T07)."""
    timer_id = seed_timer(db, due_in=timedelta(days=-3), kind="day_14")
    claim = claim_timer(db, timer_id)
    assert claim is not None
    event_id = fire_claimed_timer(db, claim)
    assert event_id is not None
    [(event_type, actor_type, case_id, occurred_at, due_at, timer_case)] = _events(db, timer_id)
    assert (event_type, actor_type, case_id) == ("DAY_14_REACHED", "timer", timer_case)
    assert occurred_at == due_at == claim.due_at
    assert db.execute("SELECT status FROM timer WHERE id = %s", (timer_id,)).fetchone() == (
        "fired",
    )
    assert fire_claimed_timer(db, claim) is None
    assert claim_timer(db, timer_id) is None
    assert len(_events(db, timer_id)) == 1


def test_a_stale_claim_cannot_fire(db: psycopg.Connection) -> None:
    """Re-claimed after the lease ran out: only the new holder fires."""
    timer_id = seed_timer(db)
    claim = claim_timer(db, timer_id)
    assert claim is not None
    stale = replace(claim, claimed_at=claim.claimed_at - timedelta(minutes=5))
    assert fire_claimed_timer(db, stale) is None
    assert _events(db, timer_id) == []
    assert fire_claimed_timer(db, claim) is not None


def test_a_kind_without_an_event_is_refused(db: psycopg.Connection) -> None:
    claim = claim_timer(db, seed_timer(db, kind="synthetic_unknown"))
    assert claim is not None
    with pytest.raises(TimerRejected):
        fire_claimed_timer(db, claim)


def test_the_scheduler_role_can_scan_claim_and_fire(db: psycopg.Connection) -> None:
    """`14 v0.5` §12: SELECT/UPDATE `timer` and INSERT of the firing event."""
    timer_id = seed_timer(db, kind="prep_60")
    db.execute("SET ROLE pls_scheduler")
    try:
        with db.cursor() as cursor:
            assert timer_id in due_timers(cursor, limit=1000)
        claim = claim_timer(db, timer_id)
        assert claim is not None
        assert fire_claimed_timer(db, claim) is not None
    finally:
        db.execute("RESET ROLE")
    assert [row[0] for row in _events(db, timer_id)] == ["PREPARATION_LIMIT_REACHED"]


# --- part 3: day 14, from the set-once anchor --------------------------------


def seed_anchor(
    db: psycopg.Connection,
    *,
    started_ago: timedelta,
    planned_in: timedelta,
    absolute_in: timedelta,
    commit: bool = True,
) -> UUID:
    case_id = uuid7()
    db.execute(
        "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
        " VALUES (%s, 'EXECUTION', 1, 'std', 'UTC')",
        (case_id,),
    )
    db.execute(
        "INSERT INTO experiment_anchor (case_id, experiment_started_at, accepted_duration_days,"
        " planned_deadline_at, absolute_deadline_at)"
        " VALUES (%s, now() - %s, 7, now() + %s, now() + %s)",
        (case_id, started_ago, planned_in, absolute_in),
    )
    if commit:
        db.commit()
    return case_id


def test_the_timebox_holds_until_the_nearest_bound(db: psycopg.Connection) -> None:
    open_case = seed_anchor(
        db,
        started_ago=timedelta(days=2),
        planned_in=timedelta(days=5),
        absolute_in=timedelta(days=5),
    )
    planned_passed = seed_anchor(
        db,
        started_ago=timedelta(days=5),
        planned_in=timedelta(minutes=-1),
        absolute_in=timedelta(days=5),
    )
    absolute_passed = seed_anchor(
        db,
        started_ago=timedelta(days=13),
        planned_in=timedelta(minutes=-2),
        absolute_in=timedelta(minutes=-1),
    )
    with db.cursor() as cursor:
        assert within_timebox(cursor, open_case)[0] is True
        assert within_timebox(cursor, planned_passed)[0] is False
        assert within_timebox(cursor, absolute_passed)[0] is False
        assert within_timebox(cursor, uuid7()) == (
            False,
            "no experiment_anchor: the experiment has not started",
        )


def test_the_deadline_instant_is_outside_the_timebox(db: psycopg.Connection) -> None:
    """Seeded and checked in one transaction, so both read the same `now()`."""
    case_id = seed_anchor(
        db,
        started_ago=timedelta(days=14),
        planned_in=timedelta(0),
        absolute_in=timedelta(0),
        commit=False,
    )
    with db.cursor() as cursor:
        assert within_timebox(cursor, case_id)[0] is False


def test_g20_is_the_timebox_guard_on_the_database_clock(db: psycopg.Connection) -> None:
    from pls.state_machine.executive import GUARD_IMPLEMENTATIONS, GUARD_OWNERS

    assert "G20_WITHIN_TIMEBOX" not in GUARD_OWNERS
    guard = GUARD_IMPLEMENTATIONS["G20_WITHIN_TIMEBOX"]
    past = seed_anchor(
        db,
        started_ago=timedelta(days=15),
        planned_in=timedelta(days=-2),
        absolute_in=timedelta(days=-1),
    )
    with db.cursor() as cursor:
        assert guard(cursor, SimpleNamespace(case_id=past), None, None)[0] is False


def test_the_day_14_timer_is_armed_once_at_the_stored_deadline(db: psycopg.Connection) -> None:
    case_id = seed_anchor(
        db,
        started_ago=timedelta(days=1),
        planned_in=timedelta(days=6),
        absolute_in=timedelta(days=13),
    )
    timer_id = arm_day_14_timer(db, case_id)
    assert timer_id is not None
    assert arm_day_14_timer(db, case_id) is None
    rows = db.execute(
        "SELECT t.kind, t.due_at = a.absolute_deadline_at FROM timer t"
        " JOIN experiment_anchor a USING (case_id) WHERE t.case_id = %s",
        (case_id,),
    ).fetchall()
    assert rows == [("day_14", True)]
    assert claim_timer(db, timer_id) is None


def test_a_case_without_an_anchor_has_no_day_14(db: psycopg.Connection) -> None:
    with pytest.raises(TimerRejected):
        arm_day_14_timer(db, uuid7())


def test_a_passed_day_14_fires_its_event(db: psycopg.Connection) -> None:
    """After an outage the deadline fires as stored, and the guard already refuses."""
    case_id = seed_anchor(
        db,
        started_ago=timedelta(days=15),
        planned_in=timedelta(days=-2),
        absolute_in=timedelta(days=-1),
    )
    timer_id = arm_day_14_timer(db, case_id)
    claim = claim_timer(db, timer_id)
    assert claim is not None
    assert fire_claimed_timer(db, claim) is not None
    assert [row[0] for row in _events(db, timer_id)] == ["DAY_14_REACHED"]


def test_g28_admits_only_the_first_start(db: psycopg.Connection) -> None:
    """No anchor and no earlier EXECUTION: startable; either one: not."""
    from pls.event_ledger import EventRecord, append_event
    from pls.state_machine.executive import GUARD_IMPLEMENTATIONS, GUARD_OWNERS

    assert "G28_EXPERIMENT_STARTABLE" not in GUARD_OWNERS
    guard = GUARD_IMPLEMENTATIONS["G28_EXPERIMENT_STARTABLE"]

    def facts(case_id: UUID) -> SimpleNamespace:
        return SimpleNamespace(case_id=case_id)

    fresh = uuid7()
    returned = uuid7()
    for case_id in (fresh, returned):
        db.execute(
            "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
            " VALUES (%s, 'USER_ACCEPTANCE', 2, 'std', 'UTC')",
            (case_id,),
        )
    with db.cursor() as cursor:
        event_id = append_event(
            cursor, EventRecord(type="SYNTHETIC_START", actor_type="system", case_id=returned)
        )
    db.execute(
        "INSERT INTO state_transition (id, case_id, event_id, from_state, to_state,"
        " guard_results_ref, case_version_before, case_version_after)"
        " VALUES (%s, %s, %s, 'USER_ACCEPTANCE', 'EXECUTION', '[]', 1, 2)",
        (uuid7(), returned, event_id),
    )
    started = seed_anchor(
        db,
        started_ago=timedelta(days=1),
        planned_in=timedelta(days=6),
        absolute_in=timedelta(days=6),
    )
    with db.cursor() as cursor:
        assert guard(cursor, facts(fresh), None, None)[0] is True
        assert guard(cursor, facts(returned), None, None) == (
            False,
            "the case has entered EXECUTION before",
        )
        assert guard(cursor, facts(started), None, None) == (
            False,
            "experiment_started_at is already set",
        )

"""TB-10: the preparation budget is the union, and it never undercounts (T08).

`11 v1.1` §10.1 is the sentence under test: «Активное время равно длине
объединения всех пересекающихся интервалов, а не сумме длительностей jobs. Если
три agents работают параллельно десять минут, бюджет уменьшается на десять
минут.» Everything here is measured against the accepted view
`preparation_budget`, on a real PostgreSQL, with instants written explicitly so
the arithmetic is checkable by hand.

`14 v0.5` §3.7 permits exactly one UPDATE on `preparation_interval` —
`ended_at` — so the fixtures below insert past intervals directly where a test
needs a span that has already elapsed. That is a fixture writing history, not
the module bypassing its own API: every assertion about what the engine does
goes through the engine.

Every value is synthetic (`22` §0.3).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import psycopg
import pytest

from pls.consent_authority.engine import consume_decision_intent, issue_decision_intent
from pls.ids import uuid7
from pls.time_budget.preparation import (
    BUDGET_CHECK_MINUTES,
    BUDGET_LIMIT_MINUTES,
    PreparationRejected,
    arm_threshold_timer,
    budget,
    close_interval,
    consumed_minutes,
    heartbeat,
    open_interval,
    reconcile_abandoned_intervals,
    thresholds_due,
)

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the preparation budget tests",
)

#: A fixed point in the past, so every span below is already elapsed and the
#: view's `COALESCE(ended_at, now())` cannot drift the numbers under the test.
T0 = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    connection = psycopg.connect(migrated_database)
    yield connection
    connection.rollback()
    connection.close()


def seed_case(db: psycopg.Connection) -> UUID:
    case_id = uuid7()
    db.execute(
        "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
        " VALUES (%s, 'CLARIFICATION', 1, 'std', 'UTC')",
        (case_id,),
    )
    db.commit()
    return case_id


def past_interval(
    db: psycopg.Connection,
    case_id: UUID,
    *,
    start: datetime,
    end: datetime | None,
    bucket: str = "clarification",
    heartbeat_at: datetime | None = None,
) -> UUID:
    """One interval written as history, for spans that have already elapsed."""
    interval_id = uuid7()
    db.execute(
        "INSERT INTO preparation_interval (id, case_id, started_at, ended_at, job_or_run_id,"
        " stage_bucket, lease_heartbeat_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (interval_id, case_id, start, end, uuid7(), bucket, heartbeat_at or start),
    )
    db.commit()
    return interval_id


def minutes(db: psycopg.Connection, case_id: UUID) -> Decimal:
    with db.cursor() as cursor:
        return consumed_minutes(cursor, case_id)


# --- the union, not the sum -------------------------------------------------


def test_three_parallel_runs_for_ten_minutes_cost_ten_minutes(db: psycopg.Connection) -> None:
    """§10.1 verbatim: three agents, ten minutes each, ten minutes of budget."""
    case_id = seed_case(db)
    for _ in range(3):
        past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=10))

    assert minutes(db, case_id) == Decimal(10)


def test_overlapping_intervals_merge_and_disjoint_ones_add(db: psycopg.Connection) -> None:
    """The general case: overlap counts once, a gap counts as a gap.

    09:00–09:10 and 09:05–09:20 merge into one span of twenty minutes;
    09:40–09:50 is separate, so the union is thirty. A sum of durations would
    say thirty-five, double-counting the five overlapping minutes.
    """
    case_id = seed_case(db)
    past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=10))
    past_interval(db, case_id, start=T0 + timedelta(minutes=5), end=T0 + timedelta(minutes=20))
    past_interval(db, case_id, start=T0 + timedelta(minutes=40), end=T0 + timedelta(minutes=50))

    assert minutes(db, case_id) == Decimal(30)


def test_a_pause_is_not_consumed(db: psycopg.Connection) -> None:
    """Waiting for Кирилл is not active work, so the gap is not in the union."""
    case_id = seed_case(db)
    past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=12))
    past_interval(
        db, case_id, start=T0 + timedelta(hours=5), end=T0 + timedelta(hours=5, minutes=8)
    )

    assert minutes(db, case_id) == Decimal(20)


def test_one_cases_preparation_is_not_anothers(db: psycopg.Connection) -> None:
    first, second = seed_case(db), seed_case(db)
    past_interval(db, first, start=T0, end=T0 + timedelta(minutes=30))

    assert minutes(db, first) == Decimal(30)
    assert minutes(db, second) == Decimal(0)


# --- opening, closing, renewing --------------------------------------------


def test_an_open_interval_counts_and_closing_fixes_it(db: psycopg.Connection) -> None:
    """An open interval counts up to now, which is the view's own definition.

    Work in flight is being consumed; waiting for it to close before counting it
    would let a case pass sixty minutes unnoticed.
    """
    case_id = seed_case(db)
    interval_id = open_interval(
        db, case_id=case_id, job_or_run_id=uuid7(), stage_bucket="clarification"
    )

    assert minutes(db, case_id) >= Decimal(0)
    close_interval(db, interval_id)
    fixed = minutes(db, case_id)
    assert db.execute(
        "SELECT ended_at IS NOT NULL FROM preparation_interval WHERE id = %s", (interval_id,)
    ).fetchone()[0]
    assert minutes(db, case_id) == fixed


def test_an_interval_is_closed_once(db: psycopg.Connection) -> None:
    """`14 v0.5` §3.7: closing is the one UPDATE, so it is not a way to move a boundary."""
    case_id = seed_case(db)
    interval_id = open_interval(
        db, case_id=case_id, job_or_run_id=uuid7(), stage_bucket="clarification"
    )
    close_interval(db, interval_id)

    with pytest.raises(PreparationRejected, match="already closed"):
        close_interval(db, interval_id)


def test_the_database_refuses_to_move_a_started_interval(db: psycopg.Connection) -> None:
    """`trg_preparation_interval_update`: only `ended_at` may change.

    This is what makes the chunked heartbeat necessary — and it is also what
    makes the budget trustworthy, because a consumed span cannot be shortened by
    rewriting where it began.
    """
    case_id = seed_case(db)
    interval_id = past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=30))

    for column, value in (("started_at", T0 + timedelta(minutes=29)), ("stage_bucket", "other")):
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            db.execute(
                f"UPDATE preparation_interval SET {column} = %s WHERE id = %s",
                (value, interval_id),
            )
        db.rollback()
    assert minutes(db, case_id) == Decimal(30)


def test_a_heartbeat_closes_one_chunk_and_opens_the_next_without_a_gap(
    db: psycopg.Connection,
) -> None:
    """The heartbeat `14 v0.5` §3.7 asks for, in the shape the table permits.

    `lease_heartbeat_at` cannot be updated — only `ended_at` can — so a renewal
    is a new chunk starting exactly where the old one ended. The union is
    therefore continuous: two rows, one span.
    """
    case_id = seed_case(db)
    job = uuid7()
    first = open_interval(db, case_id=case_id, job_or_run_id=job, stage_bucket="map")
    second = heartbeat(db, first, job_or_run_id=job, stage_bucket="map")

    rows = db.execute(
        "SELECT id, started_at, ended_at FROM preparation_interval WHERE case_id = %s"
        " ORDER BY started_at",
        (case_id,),
    ).fetchall()
    assert [row[0] for row in rows] == [first, second]
    assert rows[0][2] == rows[1][1]  # no gap, and no overlap either
    assert rows[1][2] is None

    close_interval(db, second)
    one_span = db.execute(
        "SELECT count(*) FROM (SELECT unnest(range_agg(tstzrange(started_at, ended_at, '[)')))"
        " FROM preparation_interval WHERE case_id = %s) AS spans",
        (case_id,),
    ).fetchone()[0]
    assert one_span == 1


def test_a_closed_interval_cannot_be_renewed(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    job = uuid7()
    interval_id = open_interval(db, case_id=case_id, job_or_run_id=job, stage_bucket="map")
    close_interval(db, interval_id)

    with pytest.raises(PreparationRejected, match="nothing to renew"):
        heartbeat(db, interval_id, job_or_run_id=job, stage_bucket="map")


def test_an_interval_needs_a_bucket_and_a_case(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    with pytest.raises(PreparationRejected, match="stage_bucket is empty"):
        open_interval(db, case_id=case_id, job_or_run_id=uuid7(), stage_bucket="  ")
    with pytest.raises(PreparationRejected, match="no case"):
        open_interval(db, case_id=uuid7(), job_or_run_id=uuid7(), stage_bucket="map")


# --- the crash lease: conservative, never undercounting ---------------------


def test_an_abandoned_interval_is_closed_at_the_end_of_its_lease(
    db: psycopg.Connection,
) -> None:
    """§10.1: reconciliation «не позволяющий недосчитать время».

    The last confirmed heartbeat was at 09:30 and the lease is two minutes, so
    the interval is closed at 09:32 — later than the heartbeat, because the work
    may have continued, and that is the direction the specification requires the
    error to fall in. Closing at the heartbeat would undercount by the lease.
    """
    case_id = seed_case(db)
    interval_id = past_interval(
        db, case_id, start=T0, end=None, heartbeat_at=T0 + timedelta(minutes=30)
    )

    assert reconcile_abandoned_intervals(db, lease=timedelta(minutes=2)) == 1

    ended_at = db.execute(
        "SELECT ended_at FROM preparation_interval WHERE id = %s", (interval_id,)
    ).fetchone()[0]
    assert ended_at == T0 + timedelta(minutes=32)
    assert minutes(db, case_id) == Decimal(32)


def test_reconciliation_cannot_end_an_interval_before_it_began(
    db: psycopg.Connection,
) -> None:
    """The floor: a heartbeat earlier than the start cannot shorten the interval.

    That is what a clock stepping backwards leaves behind, and the row it would
    produce — `ended_at < started_at` — is one the table's own CHECK rejects, so
    without the floor reconciliation would raise instead of closing anything.
    The interval is closed at its start, which counts zero minutes and is the
    only honest answer when the only evidence of its duration is corrupt.
    """
    case_id = seed_case(db)
    interval_id = past_interval(
        db, case_id, start=T0, end=None, heartbeat_at=T0 - timedelta(minutes=30)
    )

    assert reconcile_abandoned_intervals(db, lease=timedelta(minutes=2)) == 1

    started_at, ended_at = db.execute(
        "SELECT started_at, ended_at FROM preparation_interval WHERE id = %s", (interval_id,)
    ).fetchone()
    assert ended_at == started_at
    assert minutes(db, case_id) == Decimal(0)


def test_a_live_interval_is_left_alone(db: psycopg.Connection) -> None:
    """A heartbeat inside the lease means the process is alive, not abandoned."""
    case_id = seed_case(db)
    interval_id = open_interval(db, case_id=case_id, job_or_run_id=uuid7(), stage_bucket="map")

    assert reconcile_abandoned_intervals(db, lease=timedelta(minutes=5)) == 0
    assert (
        db.execute(
            "SELECT ended_at FROM preparation_interval WHERE id = %s", (interval_id,)
        ).fetchone()[0]
        is None
    )


# --- 45 and 60, and what a tranche does to them ----------------------------


def test_the_thresholds_come_due_at_forty_five_and_sixty(db: psycopg.Connection) -> None:
    """«Учтено 45 минут» and «Учтено 60 минут»: equality is the moment."""
    case_id = seed_case(db)
    past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=BUDGET_CHECK_MINUTES - 1))
    with db.cursor() as cursor:
        assert thresholds_due(cursor, case_id) == ()

    past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=BUDGET_CHECK_MINUTES))
    with db.cursor() as cursor:
        assert thresholds_due(cursor, case_id) == ("prep_45",)

    past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=BUDGET_LIMIT_MINUTES))
    with db.cursor() as cursor:
        assert thresholds_due(cursor, case_id) == ("prep_45", "prep_60")


def test_a_threshold_is_armed_once_per_budget(db: psycopg.Connection) -> None:
    """`14 v0.5` §4: «Однократность на исходный бюджет/tranche».

    The guarantee is `timer.firing_idempotency_key`, so the second attempt gets
    `None` from the database rather than from a check this module could get
    wrong — and two schedulers racing produce one timer.
    """
    case_id = seed_case(db)
    past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=BUDGET_LIMIT_MINUTES))

    first = arm_threshold_timer(db, case_id=case_id, kind="prep_45")
    again = arm_threshold_timer(db, case_id=case_id, kind="prep_45")

    assert first is not None
    assert again is None
    assert (
        db.execute(
            "SELECT count(*) FROM timer WHERE case_id = %s AND kind = 'prep_45'", (case_id,)
        ).fetchone()[0]
        == 1
    )
    assert (
        db.execute("SELECT firing_idempotency_key FROM timer WHERE id = %s", (first,)).fetchone()[0]
        == f"{case_id}:0:prep_45"
    )


def test_an_unknown_threshold_is_refused(db: psycopg.Connection) -> None:
    case_id = seed_case(db)
    with pytest.raises(PreparationRejected, match="unknown threshold"):
        arm_threshold_timer(db, case_id=case_id, kind="prep_90")


def test_a_tranche_raises_the_limit_without_zeroing_what_was_consumed(
    db: psycopg.Connection,
) -> None:
    """`PLS-064`, as `14 v0.5` §3.7 records it: «Аддитивен: не обнуляет consumed».

    Twenty granted minutes make the limit eighty, and the sixty already spent
    stay spent. Zeroing them would turn the limit into a claim that work already
    done did not happen — and it would let the same case consume sixty minutes
    again on every grant.

    The tranche also opens the next budget epoch, which is what lets the
    thresholds fire again: the key `(case_id, budget_epoch, kind)` changes, so
    the UNIQUE that blocked a second `prep_60` on the original budget does not
    block the one on the tranche.
    """
    case_id = seed_case(db)
    past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=BUDGET_LIMIT_MINUTES))
    first_sixty = arm_threshold_timer(db, case_id=case_id, kind="prep_60")

    with db.cursor() as cursor:
        before = budget(cursor, case_id)
    assert (before.epoch, before.limit_minutes, before.limit_reached) == (0, 60, True)

    _a_time_grant(db, case_id, minutes_granted=20)

    with db.cursor() as cursor:
        after = budget(cursor, case_id)
        assert thresholds_due(cursor, case_id) == ("prep_45",)
    assert after.consumed_minutes == before.consumed_minutes == Decimal(60)
    assert (after.epoch, after.limit_minutes, after.limit_reached) == (1, 80, False)

    on_the_tranche = arm_threshold_timer(db, case_id=case_id, kind="prep_60")
    assert on_the_tranche is not None and on_the_tranche != first_sixty
    assert (
        db.execute(
            "SELECT firing_idempotency_key FROM timer WHERE id = %s", (on_the_tranche,)
        ).fetchone()[0]
        == f"{case_id}:1:prep_60"
    )


def test_the_limit_blocks_new_preparation_work(db: psycopg.Connection) -> None:
    """§10.2: `PREPARATION_LIMIT_REACHED` «блокирует создание новых preparation jobs».

    The refusal *is* the blocking: an interval is the record of such a job
    having started, so there is no separate flag to consult and nothing that
    could disagree with the ledger. A grant from Кирилл lifts it, which is the
    only thing that may (`GrantAdditionalTime`).
    """
    case_id = seed_case(db)
    past_interval(db, case_id, start=T0, end=T0 + timedelta(minutes=BUDGET_LIMIT_MINUTES))

    with pytest.raises(PreparationRejected, match="preparation minutes"):
        open_interval(db, case_id=case_id, job_or_run_id=uuid7(), stage_bucket="map")

    _a_time_grant(db, case_id, minutes_granted=15)
    assert open_interval(db, case_id=case_id, job_or_run_id=uuid7(), stage_bucket="map") is not None


def _a_time_grant(db: psycopg.Connection, case_id: UUID, *, minutes_granted: int) -> UUID:
    """A tranche, resting on a real `extra_time` consent — the FK requires one.

    Issued and consumed through the engine rather than inserted, so the grant
    rests on a confirmation the system can actually produce (`17 v0.6` §1.2,
    `GrantAdditionalTime`: «Приостановленное подготовительное состояние; указан
    конкретный объём времени»).
    """
    dossier_id, revision_id = uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
    db.execute("INSERT INTO dossier (id, case_id) VALUES (%s, %s)", (dossier_id, case_id))
    db.execute(
        "INSERT INTO dossier_revision (id, dossier_id, revision_number, content_hash,"
        " materiality, published_at) VALUES (%s, %s, 1, %s, 'material', now())",
        (revision_id, dossier_id, content_hash),
    )
    db.execute(
        "UPDATE case_record SET current_revision_id = %s, case_version = case_version + 1"
        " WHERE id = %s",
        (revision_id, case_id),
    )
    db.commit()
    issued = issue_decision_intent(
        db,
        case_id=case_id,
        kind="extra_time",
        subject_refs={},
        shown_risks_ref="synthetic://shown/time/1",
        allowed_responses=["APPROVE", "DECLINE"],
        idempotency_key=f"idem-{uuid7()}",
        revision_id=revision_id,
        content_hash=content_hash,
    )
    consent_id = consume_decision_intent(db, issued.token).consent_id
    grant_id = uuid7()
    db.execute(
        "INSERT INTO time_grant (id, case_id, granted_minutes, consent_id) VALUES (%s, %s, %s, %s)",
        (grant_id, case_id, minutes_granted, consent_id),
    )
    db.commit()
    return grant_id

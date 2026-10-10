"""The single preparation budget and its 45/60 thresholds (TB-10).

`11 v1.1` §10.1 states the rule this module exists for: «Активное время равно
длине объединения всех пересекающихся интервалов, а не сумме длительностей
jobs. Если три agents работают параллельно десять минут, бюджет уменьшается на
десять минут.» The union is computed by the accepted view `preparation_budget`
(`14 v0.5` §3.7), so nothing here re-implements the arithmetic: the view is the
authority and this module opens, closes and reconciles the rows it reads.

**Heartbeats are chunks, not updates.** `14 v0.5` §3.7 gives
`preparation_interval` a `lease_heartbeat_at` column, and in the same table
says «закрытие `ended_at` — единственный UPDATE» — which
`trg_preparation_interval_update` enforces, so that column cannot be written a
second time. A periodically updated heartbeat is therefore not available. What
is available, and is what this module does, is to close the current interval
and open the next one in the same transaction: the union of the chunks is the
same span, every write is an INSERT plus the one permitted UPDATE, and the last
closed chunk *is* the last confirmed heartbeat. The divergence between a column
whose purpose is periodic update and a table that forbids updating it is
reported rather than patched.

**Reconciliation never undercounts.** §10.1: «При падении процесса lease
считается активным до последнего безопасно подтверждённого
heartbeat/истечения короткого lease; reconciliation выбирает консервативный
учёт, не позволяющий недосчитать время.» So an interval abandoned by a dead
process is closed at the end of its lease, not at its last heartbeat — the work
may well have continued — and never later than the present, because time that
has not passed cannot have been consumed.

**The thresholds are timers, and their one-shot guarantee is the database's.**
`03 v2.3` §10.1 строки 1–2 are fired by `FireTimer` (`17 v0.6` §1.5), and
`14 v0.5` §4 keys the 45/60 events on `(case_id, budget_epoch, kind)`. No
column of that name exists anywhere, and none is invented: the epoch is derived
from the `time_grant` rows of the case — nought while the case is on its
original budget, one after the first tranche — and the key is written into
`timer.firing_idempotency_key`, which is UNIQUE. A second attempt to arm the
same threshold for the same budget is refused by PostgreSQL.

What is **not** here: firing a timer, which is the scheduler's half of TB-10,
and the rules R65/R66 themselves, which stay closed routes until their guards
are implemented.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import psycopg

from pls.ids import uuid7

__all__ = [
    "BUDGET_CHECK_MINUTES",
    "BUDGET_LIMIT_MINUTES",
    "DEFAULT_LEASE",
    "Budget",
    "PreparationRejected",
    "arm_threshold_timer",
    "budget",
    "budget_epoch",
    "close_interval",
    "consumed_minutes",
    "heartbeat",
    "open_interval",
    "reconcile_abandoned_intervals",
    "thresholds_due",
]

#: `03 v2.3` §10.1 строка 1: «Учтено 45 минут активной подготовки».
BUDGET_CHECK_MINUTES = 45

#: `03 v2.3` §10.1 строка 2: «Учтено 60 минут подготовки». A ceiling, not a
#: promise of completion (§10.1 of `03`: «60 минут — ограничитель, а не
#: гарантия завершения»).
BUDGET_LIMIT_MINUTES = 60

#: The short lease of `11 v1.1` §10.1. An interval whose chunk has not been
#: renewed within it is treated as abandoned by a dead process.
DEFAULT_LEASE = timedelta(minutes=2)

#: The two threshold timers, and the order in which they come due.
THRESHOLDS: tuple[tuple[str, int], ...] = (
    ("prep_45", BUDGET_CHECK_MINUTES),
    ("prep_60", BUDGET_LIMIT_MINUTES),
)


class PreparationRejected(ValueError):
    """The interval or the threshold cannot be written. Nothing is written."""


@dataclass(frozen=True)
class Budget:
    """One case's preparation budget as the canonical rows now stand."""

    case_id: UUID
    consumed_minutes: Decimal
    granted_minutes: int
    epoch: int

    @property
    def limit_minutes(self) -> int:
        """The original sixty plus every tranche granted since.

        `PLS-064`, as `14 v0.5` §3.7 records it: a grant «Аддитивен: не
        обнуляет consumed». Zeroing the consumed time would make the limit a
        promise that work already done did not happen.
        """
        return BUDGET_LIMIT_MINUTES + self.granted_minutes

    @property
    def limit_reached(self) -> bool:
        return self.consumed_minutes >= self.limit_minutes

    @property
    def check_due(self) -> bool:
        return self.consumed_minutes >= BUDGET_CHECK_MINUTES


def consumed_minutes(cursor: psycopg.Cursor, case_id: UUID) -> Decimal:
    """The union length, read from the accepted view and nowhere else.

    An open interval counts up to `now()`, which is the view's own definition
    (`COALESCE(ended_at, now())`): work in flight is being consumed, and
    waiting for it to close before counting it would let a case pass sixty
    minutes without noticing.
    """
    cursor.execute(
        "SELECT coalesce(consumed_minutes, 0) FROM preparation_budget WHERE case_id = %s",
        (case_id,),
    )
    row = cursor.fetchone()
    return Decimal(0) if row is None else Decimal(str(row[0]))


def budget_epoch(cursor: psycopg.Cursor, case_id: UUID) -> tuple[int, int]:
    """`(epoch, granted_minutes)` — derived from the grants, not stored.

    `14 v0.5` §4 keys the 45/60 events on `(case_id, budget_epoch, kind)` and no
    `budget_epoch` column exists. Counting the case's `time_grant` rows gives
    exactly what the key needs: the original budget is epoch 0, and each tranche
    opens the next one, so a threshold already fired on the old budget does not
    block the same threshold on the new tranche. `time_grant` is append-only,
    so the count cannot go backwards.
    """
    cursor.execute(
        "SELECT count(*), coalesce(sum(granted_minutes), 0) FROM time_grant WHERE case_id = %s",
        (case_id,),
    )
    count, granted = cursor.fetchone()  # type: ignore[misc]
    return int(count), int(granted)


def budget(cursor: psycopg.Cursor, case_id: UUID) -> Budget:
    epoch, granted = budget_epoch(cursor, case_id)
    return Budget(
        case_id=case_id,
        consumed_minutes=consumed_minutes(cursor, case_id),
        granted_minutes=granted,
        epoch=epoch,
    )


def open_interval(
    connection: psycopg.Connection,
    *,
    case_id: UUID,
    job_or_run_id: UUID,
    stage_bucket: str,
) -> UUID:
    """Open one interval of active system work.

    `11 v1.1` §10.1 names what counts: «Model Call, fact check, Gate Record и
    Telegram-summary входят в активный интервал.» What does not is waiting for
    Кирилл or an external party, which is why closing is explicit rather than
    inferred.

    An interval is refused once the case is past its limit: §10.2 has
    `PREPARATION_LIMIT_REACHED` «блокирует создание новых preparation jobs», and
    an interval is the record of such a job having started. The refusal is the
    blocking — there is no separate flag to consult.
    """
    if not stage_bucket or not stage_bucket.strip():
        raise PreparationRejected(
            "stage_bucket is empty: `11 v1.1` §10.1 keeps the buckets «отдельно без"
            " жёстких подлимитов», and a bucket nobody named records nothing"
        )
    interval_id = uuid7()
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM case_record WHERE id = %s FOR UPDATE", (case_id,))
            if cursor.fetchone() is None:
                raise PreparationRejected(f"no case {case_id}")
            state = budget(cursor, case_id)
            if state.limit_reached:
                raise PreparationRejected(
                    f"case {case_id} has consumed {state.consumed_minutes} of its"
                    f" {state.limit_minutes} preparation minutes; `11 v1.1` §10.2 has"
                    " `PREPARATION_LIMIT_REACHED` block the creation of new preparation"
                    " jobs, and additional time is a grant from Кирилл"
                    " (`GrantAdditionalTime`), not a longer interval"
                )
            cursor.execute(
                """
                INSERT INTO preparation_interval
                  (id, case_id, started_at, job_or_run_id, stage_bucket, lease_heartbeat_at)
                VALUES (%s, %s, now(), %s, %s, now())
                """,
                (interval_id, case_id, job_or_run_id, stage_bucket),
            )
    return interval_id


def close_interval(connection: psycopg.Connection, interval_id: UUID) -> None:
    """Close one interval. The only UPDATE the table admits (`14 v0.5` §3.7)."""
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE preparation_interval SET ended_at = now()"
                " WHERE id = %s AND ended_at IS NULL",
                (interval_id,),
            )
            if cursor.rowcount != 1:
                cursor.execute(
                    "SELECT ended_at FROM preparation_interval WHERE id = %s", (interval_id,)
                )
                row = cursor.fetchone()
                if row is None:
                    raise PreparationRejected(f"no interval {interval_id}")
                raise PreparationRejected(
                    f"interval {interval_id} was already closed at {row[0]}; a second"
                    " closing would move a recorded boundary, and the table permits one"
                )


def heartbeat(
    connection: psycopg.Connection,
    interval_id: UUID,
    *,
    job_or_run_id: UUID,
    stage_bucket: str,
) -> UUID:
    """Confirm the work is still alive: close this chunk, open the next.

    Both in one transaction, so the union has no gap. This is the shape a
    heartbeat has to take here, because `lease_heartbeat_at` cannot be updated
    (see the module docstring), and it is better than an update would be in one
    respect: the confirmed time is in rows that are already immutable.
    """
    case_id = _case_of(connection, interval_id)
    new_interval = uuid7()
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE preparation_interval SET ended_at = now()"
                " WHERE id = %s AND ended_at IS NULL",
                (interval_id,),
            )
            if cursor.rowcount != 1:
                raise PreparationRejected(
                    f"interval {interval_id} is not open, so there is nothing to renew"
                )
            cursor.execute(
                """
                INSERT INTO preparation_interval
                  (id, case_id, started_at, job_or_run_id, stage_bucket, lease_heartbeat_at)
                SELECT %s, %s, ended_at, %s, %s, ended_at
                FROM preparation_interval WHERE id = %s
                """,
                (new_interval, case_id, job_or_run_id, stage_bucket, interval_id),
            )
    return new_interval


def reconcile_abandoned_intervals(
    connection: psycopg.Connection, *, lease: timedelta = DEFAULT_LEASE
) -> int:
    """Close intervals whose process died, conservatively. Returns how many.

    Conservative means the end is the lease's expiry, not the last confirmed
    heartbeat: the work may have continued after the heartbeat, and `11 v1.1`
    §10.1 forbids an accounting that could undercount.

    It is floored at `started_at`, because an interval cannot end before it
    began — the table's own CHECK would reject such a row, and a heartbeat
    earlier than the start is exactly what a clock stepping backwards leaves
    behind. It is **not** capped at `now()`: the filter only selects intervals
    whose lease expired before `now()`, so the computed end is already in the
    past, and a cap there would be a branch no test could reach.
    """
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE preparation_interval
                SET ended_at =
                        greatest(started_at, coalesce(lease_heartbeat_at, started_at) + %s)
                WHERE ended_at IS NULL
                  AND coalesce(lease_heartbeat_at, started_at) + %s < now()
                """,
                (lease, lease),
            )
            return cursor.rowcount


def thresholds_due(cursor: psycopg.Cursor, case_id: UUID) -> tuple[str, ...]:
    """Which of the two thresholds the consumed union has reached.

    Reached, not exceeded: `03 v2.3` §10.1 reads «Учтено 45 минут» and «Учтено
    60 минут», so equality is the moment. Whether a threshold has already been
    announced for this budget is not asked here — that is the UNIQUE key's
    answer, and `arm_threshold_timer` gets it from the database rather than from
    a second opinion computed here.
    """
    state = budget(cursor, case_id)
    due = []
    for kind, minutes in THRESHOLDS:
        limit = state.limit_minutes if kind == "prep_60" else minutes
        if state.consumed_minutes >= limit:
            due.append(kind)
    return tuple(due)


def arm_threshold_timer(connection: psycopg.Connection, *, case_id: UUID, kind: str) -> UUID | None:
    """Arm the 45- or 60-minute timer once per `(case_id, budget_epoch, kind)`.

    Returns the timer's id, or `None` when this threshold has already been armed
    for this budget — which is a repeat, not an error (`14 v0.5` §4: «Однократность
    на исходный бюджет/tranche»). The uniqueness is
    `timer.firing_idempotency_key`, so two schedulers racing produce one timer
    and the loser learns it from PostgreSQL.

    `due_at` is the moment the threshold was reached, which is `now()` here: the
    budget is consumed by work, not by the clock, so there is no future instant
    to wait for. `11 v1.1` §10.4 forbids recomputing a stored `due_at`, and
    nothing in this module ever rewrites one.
    """
    if kind not in {name for name, _ in THRESHOLDS}:
        raise PreparationRejected(
            f"unknown threshold {kind!r}; `03 v2.3` §10.1 has two: "
            + ", ".join(name for name, _ in THRESHOLDS)
        )
    timer_id = uuid7()
    with connection.transaction():
        with connection.cursor() as cursor:
            epoch, _ = budget_epoch(cursor, case_id)
            key = f"{case_id}:{epoch}:{kind}"
            cursor.execute(
                """
                INSERT INTO timer (id, case_id, kind, due_at, status, firing_idempotency_key)
                VALUES (%s, %s, %s, now(), 'armed', %s)
                ON CONFLICT (firing_idempotency_key) DO NOTHING
                """,
                (timer_id, case_id, kind, key),
            )
            return timer_id if cursor.rowcount == 1 else None


def _case_of(connection: psycopg.Connection, interval_id: UUID) -> UUID:
    row = connection.execute(
        "SELECT case_id FROM preparation_interval WHERE id = %s", (interval_id,)
    ).fetchone()
    if row is None:
        raise PreparationRejected(f"no interval {interval_id}")
    return row[0]

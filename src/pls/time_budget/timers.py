"""Claiming, selecting and firing timers (TB-10, timer half).

`17 v0.6` §1.2 registers `FireTimer` for the scheduler with «claim по lease;
firing_idempotency_key». This module is the first half of that sentence and
nothing more: it takes a timer for one scheduler process for the length of a
lease, then the second half — «event по kind таймера» — in the mode `17 v0.6`
§5 names for a hold: «материализовать событие без перехода». None of this is a
new command; these are the steps `FireTimer` is made of. Resolving the rule the
event triggers (R49, R50, R65, R66, R75, R76 …) and taking its transition is the
executive's job and is not done here.

**Day 14 is held twice.** The `day_14` timer announces the absolute deadline
(`DAY_14_REACHED`, R75/R76), and `within_timebox` — `G20_WITHIN_TIMEBOX` —
refuses at the moment of the command, against the database clock, whatever the
scheduler did. `11 v1.1` §17 строка 6: «startup читает старый `due_at`; action
guard сравнивает DB time, а не scheduler memory». Both read the set-once
`experiment_anchor`; neither writes it. Inserting the anchor belongs to the
`G28` bundle of the executive, which is not here.

**One claim, decided by PostgreSQL.** The claim is a single conditional
`UPDATE ... RETURNING`. Two schedulers racing for the same row serialise on its
row lock, and under READ COMMITTED the second re-evaluates the `WHERE` against
the row the first committed: the timer is then `claimed` with a live lease, the
condition is false, and the second claims nothing. No read-then-write window
exists to lose (T05, «двойной timer claim»).

**A lease, not ownership.** A claim that is not followed by firing — the process
died — must not strand the timer, or a deadline would silently never fire. So a
`claimed` timer whose `last_claim_at + claim_lease` has passed is claimable
again. A lease must therefore be positive: a zero lease would expire the moment
it was taken and let a concurrent scheduler take the same timer. A `claimed`
row with no recorded lease has no protection and is claimable: stranding it
would be the worse error.

**The stored `due_at` is the only clock read for due-ness.** `14 v0.5` §3.7:
«scheduler выбирает по сохранённому due_at». A timer whose `due_at` is in the
future cannot be claimed, and nothing here recomputes or writes `due_at` —
`trg_timer_update` would refuse it anyway, since only `status`,
`last_claim_at` and `claim_lease` may change. Those three are also exactly the
columns `pls_scheduler` may update (`14 v0.5` §12).

Time is the database's `now()`, the same clock the lease is compared against,
so a scheduler host whose clock drifts cannot extend or shorten a lease.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import psycopg

from pls.event_ledger import EventRecord, append_event
from pls.ids import uuid7

__all__ = [
    "DEFAULT_CLAIM_LEASE",
    "TIMER_EVENTS",
    "TimerClaim",
    "TimerRejected",
    "arm_day_14_timer",
    "claim_timer",
    "due_timers",
    "fire_claimed_timer",
    "within_timebox",
]

#: The event each timer kind materialises, by the trigger names of `03 v2.3`
#: §§6, 9, 10 that the RuleCatalog binds to `FireTimer`. The kinds are those
#: `14 v0.5` §3.7 lists. `EXPERIMENT_DEADLINE_REACHED` (R24) is also fired by
#: `FireTimer`, but §3.7 names no timer kind for it, so none is invented: a timer
#: of a kind not listed here cannot be fired.
TIMER_EVENTS: dict[str, str] = {
    "reminder_24h": "USER_WAIT_24H",
    "pause_72h": "USER_WAIT_72H",
    "external_control": "EXTERNAL_CONTROL_DEADLINE_REACHED",
    "deferred_decision": "DEFERRED_DECISION_DEADLINE_REACHED",
    "prep_45": "PREPARATION_BUDGET_CHECK",
    "prep_60": "PREPARATION_LIMIT_REACHED",
    "day_14": "DAY_14_REACHED",
}

#: How long a claim protects a timer from a second scheduler. Long enough to
#: fire one timer in one transaction, short enough that a dead scheduler delays
#: a deadline by minutes, not hours.
DEFAULT_CLAIM_LEASE = timedelta(minutes=2)


class TimerRejected(ValueError):
    """A claim request that cannot be valid whatever the timer's state."""


@dataclass(frozen=True)
class TimerClaim:
    timer_id: UUID
    case_id: UUID
    kind: str
    due_at: datetime
    firing_idempotency_key: str
    claimed_at: datetime
    lease: timedelta

    @property
    def lease_expires_at(self) -> datetime:
        return self.claimed_at + self.lease


def claim_timer(
    connection: psycopg.Connection,
    timer_id: UUID,
    *,
    lease: timedelta = DEFAULT_CLAIM_LEASE,
) -> TimerClaim | None:
    """Claim one due timer for `lease`, or return `None` if it is not claimable.

    Claimable means due (`due_at <= now()`) and either `armed`, or `claimed`
    with an expired lease. Not claimable — `None`, not an error — covers a timer
    that another scheduler holds, one already fired or cancelled, one not yet
    due, and one that does not exist: for the caller all of these mean "not
    yours to fire now".

    Run inside the caller's transaction, if there is one, the row lock is held
    until that transaction ends, so a scheduler can claim and fire atomically.
    """
    if lease <= timedelta(0):
        raise TimerRejected(f"a claim lease must be positive, got {lease}")
    with connection.transaction():
        row = connection.execute(
            """
            UPDATE timer
            SET status = 'claimed', last_claim_at = now(), claim_lease = %s
            WHERE id = %s
              AND due_at <= now()
              AND (status = 'armed'
                   OR (status = 'claimed'
                       AND coalesce(last_claim_at + claim_lease <= now(), true)))
            RETURNING id, case_id, kind, due_at, firing_idempotency_key,
                      last_claim_at, claim_lease
            """,
            (lease, timer_id),
        ).fetchone()
    if row is None:
        return None
    return TimerClaim(*row)


def due_timers(cursor: psycopg.Cursor, *, limit: int = 100) -> list[UUID]:
    """Ids of the timers a scheduler should try to claim, oldest `due_at` first.

    The overdue scan of `11 v1.1` §15.3 («scheduler сканирует overdue timers»)
    reads the stored `due_at` and nothing else: no calendar rule, time zone or
    kind is consulted, so a timer missed while the scheduler was down is found
    on the first scan after restart, with the deadline it was armed with (T07).
    A claim whose lease expired is included, for the same reason claim_timer
    accepts it. The list is a hint, not a reservation: `claim_timer` decides.
    """
    if limit <= 0:
        raise TimerRejected(f"limit must be positive, got {limit}")
    cursor.execute(
        """
        SELECT id FROM timer
        WHERE due_at <= now()
          AND (status = 'armed'
               OR (status = 'claimed'
                   AND coalesce(last_claim_at + claim_lease <= now(), true)))
        ORDER BY due_at, id
        LIMIT %s
        """,
        (limit,),
    )
    return [row[0] for row in cursor.fetchall()]


def fire_claimed_timer(connection: psycopg.Connection, claim: TimerClaim) -> UUID | None:
    """Mark a claimed timer fired and append its event, in one transaction.

    Returns the event's id, or `None` when the claim is no longer this caller's —
    another scheduler re-claimed it after the lease ran out, or it was already
    fired or cancelled. The guard is `last_claim_at` equal to the claim's own
    instant, so a stale claim cannot fire a timer that someone else now holds.
    `status` goes `claimed` → `fired` once, so the timer's event is appended at
    most once; `firing_idempotency_key` names that once (`14 v0.5` §4) and is
    the event's `actor_id`. The event occurred at the stored `due_at` — the
    deadline is what happened — and is recorded now, so a late firing after an
    outage neither moves the deadline nor hides that it was late.
    """
    event_type = TIMER_EVENTS.get(claim.kind)
    if event_type is None:
        raise TimerRejected(
            f"timer kind {claim.kind!r} has no event; known kinds: " + ", ".join(TIMER_EVENTS)
        )
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE timer SET status = 'fired'
                WHERE id = %s AND status = 'claimed' AND last_claim_at = %s
                """,
                (claim.timer_id, claim.claimed_at),
            )
            if cursor.rowcount != 1:
                return None
            return append_event(
                cursor,
                EventRecord(
                    type=event_type,
                    actor_type="timer",
                    case_id=claim.case_id,
                    actor_id=claim.firing_idempotency_key,
                    occurred_at=claim.due_at,
                ),
            )


def arm_day_14_timer(connection: psycopg.Connection, case_id: UUID) -> UUID | None:
    """Arm the `day_14` timer at the anchor's stored `absolute_deadline_at`.

    Once per case: the key is `{case_id}:day_14` in the UNIQUE
    `firing_idempotency_key`, so a repeat returns `None` and two racing callers
    produce one timer. The deadline is copied from `experiment_anchor`, never
    computed here, so the timer and the guard cannot disagree about it. A case
    with no anchor has no experiment and no day 14: refused, not defaulted.
    """
    timer_id = uuid7()
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT absolute_deadline_at FROM experiment_anchor WHERE case_id = %s",
                (case_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise TimerRejected(f"case {case_id} has no experiment_anchor, so no day 14")
            cursor.execute(
                """
                INSERT INTO timer (id, case_id, kind, due_at, status, firing_idempotency_key)
                VALUES (%s, %s, 'day_14', %s, 'armed', %s)
                ON CONFLICT (firing_idempotency_key) DO NOTHING
                """,
                (timer_id, case_id, row[0], f"{case_id}:day_14"),
            )
            return timer_id if cursor.rowcount == 1 else None


def within_timebox(cursor: psycopg.Cursor, case_id: UUID) -> tuple[bool, str]:
    """`G20_WITHIN_TIMEBOX` (`03 v2.3` §5): the verdict and its reason.

    «Текущему эксперименту менее 14 дней и действие находится внутри принятого
    срока.» Passes only while the database's `now()` is strictly before every
    bound the anchor holds: start + 14 days, the accepted (planned) deadline and
    the absolute deadline. At the deadline itself the timebox is over — that is
    the instant `DAY_14_REACHED` names. No anchor means no experiment whose
    timebox could contain the action, so the guard fails closed.
    """
    cursor.execute(
        """
        SELECT now(),
               least(experiment_started_at + interval '14 days',
                     planned_deadline_at, absolute_deadline_at)
        FROM experiment_anchor WHERE case_id = %s
        """,
        (case_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return False, "no experiment_anchor: the experiment has not started"
    now, bound = row
    if now < bound:
        return True, f"within the timebox until {bound.isoformat()}"
    return False, f"timebox ended at {bound.isoformat()}"

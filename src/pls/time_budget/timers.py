"""Claiming a timer under a lease (TB-10, timer half, part 1).

`17 v0.6` §1.2 registers `FireTimer` for the scheduler with «claim по lease;
firing_idempotency_key». This module is the first half of that sentence and
nothing more: it takes a timer for one scheduler process for the length of a
lease. It is not a new command; it is the claim step `FireTimer` runs before it
fires. Firing itself (the event by kind, `status = 'fired'`), the overdue scan
and the anchor/day-14 guards are later parts of TB-10.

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

__all__ = [
    "DEFAULT_CLAIM_LEASE",
    "TimerClaim",
    "TimerRejected",
    "claim_timer",
]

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

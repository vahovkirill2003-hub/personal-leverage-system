"""Invariant monitor: the second line of defence of `20` §2.2 п. 2.

The monitor compares projections against the ledger and against stored hashes
(`14` §10.2, implemented in `integrity_checks`) and puts a diverging case under
diagnostic hold. It runs in the `scheduler` process under the `pls_monitor`
role, so a compromised worker can neither silence it nor borrow its privileges
(`PLS-074`): different process, different role, and the role's write privileges
are granted by column.

Its authority is deliberately thin. It can say "these two records disagree" and
nothing else — it never repairs, never advances a case, and never decides what
the truth was. Repair is the operator's, through the recovery commands of
`17 v0.3` §3.9.
"""

from __future__ import annotations

import psycopg

from pls.observability.integrity_checks import (
    CHECKS,
    UNIMPLEMENTED_CHECKS,
    Divergence,
    check_content_hashes,
    check_projection_against_ledger,
    check_revision_pointer,
    scan,
)
from pls.state_machine import CaseFacts
from pls.state_machine.hold import (
    DivergenceResolved,
    HoldAlreadyActive,
    enter_diagnostic_hold,
)


class MonitorConnectionMisuse(RuntimeError):
    """`scan_and_hold` was handed a connection with work already in flight.

    The function owns its transactions: it commits each hold on its own, so a
    caller's open transaction would either be committed along with them or, if
    the caller never commits, silently swallow the holds. Neither is acceptable
    for the process whose whole job is to be believed, so the misuse is refused
    instead of guessed at.
    """


def _requires_idle(connection: psycopg.Connection) -> None:
    if connection.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise MonitorConnectionMisuse(
            "scan_and_hold requires a connection it owns, with no transaction in flight"
        )


def scan_and_hold(connection: psycopg.Connection) -> list[Divergence]:
    """Scan, then hold each diverging case (`20` §2.2, `14` §10.2).

    Two properties this function must have and did not get for free:

    **Each hold is committed on its own.** The scan runs in its own transaction
    and that transaction is closed before any hold is written. Otherwise the
    holds nest as savepoints inside the scan's transaction, and every one of
    them is lost when the connection closes — the monitor would appear to work
    while holding nothing outside its own session.

    **The divergence is re-established under the row lock.** The scan reads
    without locking, so a writer may commit in between and bring the case back
    into agreement; `precondition` re-runs the checks for that one case inside
    the hold transaction. Note the guarantee this rests on: every path that
    changes a case takes `SELECT … FOR UPDATE` on its row first (`17` §3.3 шаг 1,
    §3.9 шаг 1). A future writer that skips that lock would defeat the
    re-check — which is what the `SM-APP-01` guardrail exists to prevent.

    A case already held is skipped rather than reported twice: the operator is
    working on it and a second notification would say nothing new.
    """
    _requires_idle(connection)

    with connection.cursor() as cursor:
        divergences = scan(cursor)
    connection.rollback()  # the scan is read-only; close its transaction before writing

    held: list[Divergence] = []
    for divergence in divergences:

        def still_diverging(cursor: psycopg.Cursor, facts: CaseFacts) -> bool:
            return bool(scan(cursor, facts.case_id))

        try:
            enter_diagnostic_hold(
                connection,
                divergence.case_id,
                reason=divergence.as_reason(),
                actor_type="system",
                actor_id="invariant-monitor",
                divergence_code=divergence.code,
                precondition=still_diverging,
            )
        except (HoldAlreadyActive, DivergenceResolved):
            continue
        held.append(divergence)
    return held


__all__ = [
    "CHECKS",
    "UNIMPLEMENTED_CHECKS",
    "Divergence",
    "MonitorConnectionMisuse",
    "check_content_hashes",
    "check_projection_against_ledger",
    "check_revision_pointer",
    "scan",
    "scan_and_hold",
]

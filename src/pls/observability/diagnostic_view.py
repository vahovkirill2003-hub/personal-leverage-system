"""Read-only diagnostic view of one case (architecture §13.4, TB-34).

`21` §4 п. 1 tells the operator what to do when a hold fires: open this view,
read `reason_event_id` and the divergence, and **not** edit rows in the
database. This module is the first half of that instruction; the second half is
enforced rather than trusted.

**Read-only is a property of the transaction, not of the caller's manners.**
Every read here runs inside `SET TRANSACTION READ ONLY`, so PostgreSQL refuses
any write for its duration — including writes the connecting role is otherwise
entitled to make. That matters because the role with the broadest read access
in this system, `pls_monitor`, also holds two write privileges (`PLS-074`,
`PLS-076`): a viewer that merely *chose* not to use them would be relying on
code discipline for a property the architecture states flatly.

The composition follows §13.4 exactly: case snapshot, recent events, active
timers, pending outbox, gate records on their exact revision, open intents and
authorities, agent runs with their calls, and integrity warnings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg

from pls.observability.integrity_checks import Divergence, scan
from pls.state_machine import CaseFacts, load_case_facts
from pls.state_machine.hold import RECOVERY_EVENT_TYPES

#: How many of the most recent events the view prints. §13.4 asks for "последние
#: events" without a number; a small window keeps the report readable, and the
#: ledger stays available in full to anyone who needs more.
RECENT_EVENTS = 20


class CaseNotFound(LookupError):
    """The requested case does not exist; nothing was read and nothing written."""


@dataclass(frozen=True)
class HoldView:
    """The current hold and the reason event it points at (`17 v0.3` §5)."""

    active: bool
    reason_event_id: UUID | None = None
    reason_event_type: str | None = None
    reason_payload: str | None = None
    entered_at: datetime | None = None
    recovery_events: tuple[tuple[UUID, str, str | None, datetime], ...] = ()


@dataclass(frozen=True)
class CaseDiagnostic:
    """Everything §13.4 requires the view to show for one case."""

    facts: CaseFacts
    hold: HoldView
    divergences: tuple[Divergence, ...]
    recent_events: tuple[tuple[UUID, str, str, datetime], ...] = ()
    active_timers: tuple[tuple[str, datetime, str], ...] = ()
    pending_outbox: tuple[tuple[str, str, str, int], ...] = ()
    gate_records: tuple[tuple[str, str, str, UUID | None, str | None], ...] = ()
    open_intents: tuple[tuple[UUID, str, str, datetime], ...] = ()
    active_grants: tuple[tuple[UUID, str, str | None, str], ...] = ()
    runs_and_calls: tuple[tuple[UUID, str, str, str, int], ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)


def _rows(cursor: psycopg.Cursor, sql: str, params: tuple[object, ...]) -> list[tuple]:
    cursor.execute(sql, params)
    return list(cursor.fetchall())


def read_case(connection: psycopg.Connection, case_id: UUID) -> CaseDiagnostic:
    """Collect the §13.4 report for one case, inside a read-only transaction.

    The transaction is declared read-only before anything is read, so the whole
    report is taken from one consistent snapshot **and** no statement issued
    while assembling it can write, whatever privileges the role carries.
    """
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")

            try:
                facts = load_case_facts(cursor, case_id, lock=False)
            except Exception as error:  # the loader raises for an absent case
                raise CaseNotFound(f"case {case_id} does not exist") from error

            hold = _read_hold(cursor, facts)
            divergences = tuple(scan(cursor, case_id))

            recent_events = tuple(
                _rows(
                    cursor,
                    """
                    SELECT id, type, actor_type, occurred_at
                    FROM event WHERE case_id = %s
                    ORDER BY occurred_at DESC, id DESC LIMIT %s
                    """,
                    (case_id, RECENT_EVENTS),
                )
            )
            active_timers = tuple(
                _rows(
                    cursor,
                    """
                    SELECT kind, due_at, status FROM timer
                    WHERE case_id = %s AND status IN ('armed','claimed')
                    ORDER BY due_at
                    """,
                    (case_id,),
                )
            )
            pending_outbox = tuple(
                _rows(
                    cursor,
                    """
                    SELECT logical_notification_id, kind, status, attempts FROM outbox
                    WHERE case_id = %s AND status <> 'delivered'
                    ORDER BY logical_notification_id
                    """,
                    (case_id,),
                )
            )
            gate_records = tuple(
                _rows(
                    cursor,
                    """
                    SELECT gate_type, mode, result, revision_id, content_hash
                    FROM gate_record WHERE case_id = %s ORDER BY id
                    """,
                    (case_id,),
                )
            )
            open_intents = tuple(
                _rows(
                    cursor,
                    """
                    SELECT id, kind, status, expires_at FROM decision_intent
                    WHERE case_id = %s AND status = 'pending' ORDER BY expires_at
                    """,
                    (case_id,),
                )
            )
            active_grants = tuple(
                _rows(
                    cursor,
                    """
                    SELECT id, status, scope_action_ref, scope_purpose
                    FROM authority_grant WHERE case_id = %s AND status = 'active' ORDER BY id
                    """,
                    (case_id,),
                )
            )
            runs_and_calls = tuple(
                _rows(
                    cursor,
                    """
                    SELECT r.id, r.role, r.purpose, r.status, count(c.id)::int
                    FROM agent_run r
                    LEFT JOIN model_call c ON c.agent_run_id = r.id
                    WHERE r.case_id = %s
                    GROUP BY r.id, r.role, r.purpose, r.status
                    ORDER BY r.id
                    """,
                    (case_id,),
                )
            )

    return CaseDiagnostic(
        facts=facts,
        hold=hold,
        divergences=divergences,
        recent_events=recent_events,
        active_timers=active_timers,
        pending_outbox=pending_outbox,
        gate_records=gate_records,
        open_intents=open_intents,
        active_grants=active_grants,
        runs_and_calls=runs_and_calls,
    )


def _read_hold(cursor: psycopg.Cursor, facts: CaseFacts) -> HoldView:
    """Resolve the current hold into what `21` §4 п. 1 tells the operator to read.

    The recovery events are those of *this* episode: they are matched by
    causation to the reason event, exactly as the exit gate matches them, so the
    view and the gate cannot disagree about what has been done so far.
    """
    if not facts.diagnostic_hold or facts.reason_event_id is None:
        return HoldView(active=False)

    cursor.execute(
        "SELECT type, payload_ref, occurred_at FROM event WHERE id = %s",
        (facts.reason_event_id,),
    )
    row = cursor.fetchone()
    reason_type, payload, entered_at = row if row is not None else (None, None, None)

    recovery = tuple(
        _rows(
            cursor,
            """
            SELECT id, type, payload_ref, occurred_at
            FROM event
            WHERE case_id = %s AND causation_id = %s AND type = ANY(%s)
            ORDER BY occurred_at, id
            """,
            (facts.case_id, facts.reason_event_id, list(RECOVERY_EVENT_TYPES)),
        )
    )
    return HoldView(
        active=True,
        reason_event_id=facts.reason_event_id,
        reason_event_type=reason_type,
        reason_payload=payload,
        entered_at=entered_at,
        recovery_events=recovery,
    )


def render(diagnostic: CaseDiagnostic) -> str:
    """Render the report as plain text for a terminal.

    The hold and the divergences come first: when this view is opened it is
    usually because a hold fired, and `21` §4 п. 1 sends the operator to those
    two things before anything else.
    """
    facts = diagnostic.facts
    lines = [
        f"case {facts.case_id}",
        f"  state       {facts.current_state}  version {facts.case_version}"
        f"  status {facts.current_status or '-'}",
        f"  depth       {facts.depth_level}   timezone {facts.timezone}",
        f"  terminal    {facts.terminal_locked_at or '-'}",
        f"  revision    {facts.current_revision_id or '-'}",
        "",
    ]

    hold = diagnostic.hold
    if hold.active:
        lines += [
            "DIAGNOSTIC HOLD — active",
            f"  reason event {hold.reason_event_id} ({hold.reason_event_type})",
            f"  entered at   {hold.entered_at}",
            f"  reason       {hold.reason_payload}",
        ]
        if hold.recovery_events:
            lines.append("  recovery commands in this episode:")
            lines += [
                f"    {occurred}  {kind}  {payload or ''}".rstrip()
                for _, kind, payload, occurred in hold.recovery_events
            ]
        else:
            lines.append("  recovery commands in this episode: none — the exit gate will refuse")
    else:
        lines.append("DIAGNOSTIC HOLD — none")
    lines.append("")

    lines.append(f"INTEGRITY WARNINGS ({len(diagnostic.divergences)})")
    lines += (
        [f"  {d.code}: {d.detail}" for d in diagnostic.divergences]
        if diagnostic.divergences
        else ["  none"]
    )
    lines.append("")

    def section(title: str, rows: tuple, fmt) -> None:
        lines.append(f"{title} ({len(rows)})")
        lines.extend(f"  {fmt(row)}" for row in rows) if rows else lines.append("  none")
        lines.append("")

    section(
        "RECENT EVENTS",
        diagnostic.recent_events,
        lambda r: f"{r[3]}  {r[1]}  by {r[2]}  {r[0]}",
    )
    if len(diagnostic.recent_events) == RECENT_EVENTS:
        # Say so rather than let a truncated list read as the whole history.
        lines.insert(
            len(lines) - 1,
            f"  (most recent {RECENT_EVENTS}; the ledger holds more)",
        )
    section("ACTIVE TIMERS", diagnostic.active_timers, lambda r: f"{r[1]}  {r[0]}  {r[2]}")
    section(
        "PENDING OUTBOX",
        diagnostic.pending_outbox,
        lambda r: f"{r[0]}  {r[1]}  {r[2]}  attempts={r[3]}",
    )
    section(
        "GATE RECORDS (exact revision)",
        diagnostic.gate_records,
        lambda r: f"{r[0]}/{r[1]}  {r[2]}  revision {r[3]}  hash {r[4]}",
    )
    section(
        "OPEN INTENTS", diagnostic.open_intents, lambda r: f"{r[1]}  {r[2]}  expires {r[3]}  {r[0]}"
    )
    section(
        "ACTIVE AUTHORITIES",
        diagnostic.active_grants,
        lambda r: f"{r[1]}  {r[2] or '-'}  {r[3] or '-'}  {r[0]}",
    )
    section(
        "AGENT RUNS / CALLS",
        diagnostic.runs_and_calls,
        lambda r: f"{r[1]}/{r[2]}  {r[3]}  calls={r[4]}  {r[0]}",
    )

    lines.append(
        "Editing a row by hand is not a supported operation (architecture §13.4). "
        "Repair goes through the recovery commands of `17 v0.3` §3.9."
    )
    return "\n".join(lines)


__all__ = [
    "RECENT_EVENTS",
    "CaseDiagnostic",
    "CaseNotFound",
    "HoldView",
    "read_case",
    "render",
]

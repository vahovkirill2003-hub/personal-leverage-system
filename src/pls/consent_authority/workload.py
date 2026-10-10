"""The workload ledger and the 5-hour weekly limit of `PLS-008` (TB-09).

The week was an open decision of `14 v0.5` §13 and is no longer open: record 2
of journal `16 v1.5` ratifies «календарная ISO-неделя (пн–вс) в timezone кейса»
and fixes `workload_ledger.week_key` as the ISO year-week. So the key is
computed, never passed in: a caller that could pass `'2026-W41'` could also pass
last week's, and the aggregate the limit is measured over would stop meaning
anything. The timezone comes from `case_record.timezone`, because the same
instant belongs to different ISO weeks in different zones and the case's zone is
the one the limit is self-checked in.

**Recording never refuses on the limit.** `03 v2.3` §10.2 строка 1 makes
reaching the limit a *trigger* — `USER_LOAD_LIMIT_REACHED`, with new actions
suspended and `R71`'s four mandatory records — not an error. Refusing to write
a true fact would make the ledger disagree with the week that actually
happened, and `workload_ledger` is append-only (`14 v0.5` §3), so a refused
minute is a lost minute. What this module therefore returns is the verdict:
the week's total after the write, and whether the limit is now reached. The
suspension and the routes out of it (`R71`–`R73`, command
`RecordWorkloadOutcome`) stay closed in `executive.py`; what was missing for
them was the authoritative aggregate, and this is it.

No lock is taken. The limit is not enforced at write time, so two concurrent
inserts cannot race each other into an illegal state; the verdict each one
returns is the state as of its own transaction, and `limit_reached` is
recomputed from the rows by `workload_for_week` whenever it is needed again,
which is what a resolver will do rather than trust a stored flag.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg

from pls.ids import uuid7

__all__ = [
    "WEEKLY_LIMIT_MINUTES",
    "WorkloadRejected",
    "WorkloadWeek",
    "iso_week_key",
    "record_workload",
    "workload_for_week",
]

#: `PLS-008`: пять часов внешних действий в неделю. In minutes, because that is
#: the unit `workload_ledger.reported_minutes` is kept in.
WEEKLY_LIMIT_MINUTES = 5 * 60


class WorkloadRejected(ValueError):
    """The report cannot be recorded. Nothing is written."""


@dataclass(frozen=True)
class WorkloadWeek:
    """One case's reported load for one ISO week, and the `PLS-008` verdict."""

    case_id: UUID
    week_key: str
    reported_minutes: int
    limit_minutes: int = WEEKLY_LIMIT_MINUTES

    @property
    def limit_reached(self) -> bool:
        """`03 v2.3` §10.2 строка 1: «Учтено 5 часов … за неделю».

        Reached, not exceeded: at exactly five hours the week's allowance is
        spent, and `PLS-008` makes going beyond it conditional on an explicit
        confirmation. Treating equality as "still room" would grant the first
        minute of the sixth hour for free.
        """
        return self.reported_minutes >= self.limit_minutes

    @property
    def remaining_minutes(self) -> int:
        return max(0, self.limit_minutes - self.reported_minutes)


def iso_week_key(moment: datetime, timezone: str, cursor: psycopg.Cursor) -> str:
    """`YYYY-Www` for `moment` as seen in `timezone` (record 2 of `16 v1.5`).

    PostgreSQL does the conversion and the ISO arithmetic rather than Python:
    the zone name is the one stored on the case, the database is where the
    `week_key` CHECK lives, and `isoyear` is the year the ISO week belongs to,
    which in the days around New Year is not the calendar year. Formatting it
    here with `%Y` would put `2027-W01` days into `2026-W01`.
    """
    cursor.execute(
        """
        SELECT to_char(local, 'IYYY') || '-W' || to_char(local, 'IW')
        FROM (SELECT (%s::timestamptz AT TIME ZONE %s) AS local) AS t
        """,
        (moment, timezone),
    )
    row = cursor.fetchone()
    if row is None or row[0] is None:  # pragma: no cover - a NOT NULL zone and instant
        raise WorkloadRejected(f"could not place {moment!r} in a week of timezone {timezone!r}")
    return row[0]


def _case_timezone(cursor: psycopg.Cursor, case_id: UUID) -> str:
    cursor.execute("SELECT timezone FROM case_record WHERE id = %s", (case_id,))
    row = cursor.fetchone()
    if row is None:
        raise WorkloadRejected(f"no case {case_id}: load is reported against a case that exists")
    return row[0]


def workload_for_week(cursor: psycopg.Cursor, case_id: UUID, week_key: str) -> WorkloadWeek:
    """The week's total from the rows themselves — the authoritative aggregate.

    `14 v0.5` §3 keeps the guard «по агрегату week_key», so the total is summed
    on every read instead of being maintained anywhere. There is no counter to
    drift.
    """
    cursor.execute(
        "SELECT coalesce(sum(reported_minutes), 0) FROM workload_ledger"
        " WHERE case_id = %s AND week_key = %s",
        (case_id, week_key),
    )
    total = cursor.fetchone()[0]  # type: ignore[index]
    return WorkloadWeek(case_id=case_id, week_key=week_key, reported_minutes=int(total))


def record_workload(
    connection: psycopg.Connection,
    *,
    case_id: UUID,
    reported_minutes: int,
    source_ref: str,
    occurred_at: datetime | None = None,
) -> WorkloadWeek:
    """Append one report and return the week it landed in, with its verdict.

    `occurred_at` is when the external action happened, which is what decides
    the week; it defaults to server time. It is not the time the report was
    written: a Monday report about Sunday's work belongs to Sunday's week, and
    the ledger is the record of the week that happened.
    """
    if reported_minutes < 0:
        raise WorkloadRejected(f"reported_minutes {reported_minutes} is negative")
    if not source_ref or not source_ref.strip():
        raise WorkloadRejected(
            "source_ref is empty: the ledger row has to say which action it reports,"
            " or the week's total cannot be checked against anything"
        )

    with connection.transaction():
        with connection.cursor() as cursor:
            timezone = _case_timezone(cursor, case_id)
            if occurred_at is None:
                cursor.execute("SELECT now()")
                occurred_at = cursor.fetchone()[0]  # type: ignore[index]
            week_key = iso_week_key(occurred_at, timezone, cursor)
            cursor.execute(
                "INSERT INTO workload_ledger (id, case_id, week_key, reported_minutes,"
                " source_ref) VALUES (%s, %s, %s, %s, %s)",
                (uuid7(), case_id, week_key, reported_minutes, source_ref),
            )
            return workload_for_week(cursor, case_id, week_key)

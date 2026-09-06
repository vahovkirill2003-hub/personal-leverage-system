"""Invariant monitor: the second line of defence of `20` §2.2 п. 2.

The monitor compares projections against the ledger and against stored hashes
(`14` §10.2) and puts a diverging case under diagnostic hold. It runs in the
`scheduler` process under the `pls_monitor` role, so a compromised worker can
neither silence it nor borrow its privileges (`PLS-074`): different process,
different role, and the role's two write privileges are granted by column.

Its authority is deliberately thin. It can say "these two records disagree" and
nothing else — it never repairs, never advances a case, and never decides what
the truth was. Repair is the operator's, through the recovery commands of
`17 v0.3` §3.9.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import psycopg

from pls.state_machine.hold import DivergenceCode, HoldAlreadyActive, enter_diagnostic_hold


@dataclass(frozen=True)
class Divergence:
    """One disagreement found between two canonical records."""

    case_id: UUID
    code: DivergenceCode
    detail: str

    def as_reason(self) -> str:
        return self.detail


def check_projection_against_ledger(cursor: psycopg.Cursor) -> list[Divergence]:
    """`case` against its last `state_transition` — version and state (`14` §10.2).

    A case with no transitions at all is not a divergence here: it has not been
    created through the genesis transition yet, and inventing a finding for it
    would be the monitor asserting more than it read.
    """
    cursor.execute(
        """
        SELECT c.id, c.current_state, c.case_version, t.to_state, t.case_version_after
        FROM case_record c
        JOIN LATERAL (
          SELECT to_state, case_version_after
          FROM state_transition
          WHERE case_id = c.id
          ORDER BY case_version_after DESC
          LIMIT 1
        ) t ON true
        WHERE c.current_state IS DISTINCT FROM t.to_state
           OR c.case_version IS DISTINCT FROM t.case_version_after
        """
    )
    return [
        Divergence(
            case_id=row[0],
            code=DivergenceCode.PROJECTION_VS_LEDGER,
            detail=f"projection {row[1]}@{row[2]} disagrees with ledger {row[3]}@{row[4]}",
        )
        for row in cursor.fetchall()
    ]


def check_revision_pointer(cursor: psycopg.Cursor) -> list[Divergence]:
    """`current_revision_id` against the highest published revision (`14` §10.2)."""
    cursor.execute(
        """
        SELECT c.id, c.current_revision_id, m.latest
        FROM case_record c
        JOIN dossier d ON d.case_id = c.id
        JOIN LATERAL (
          SELECT id AS latest
          FROM dossier_revision
          WHERE dossier_id = d.id AND published_at IS NOT NULL
          ORDER BY revision_number DESC
          LIMIT 1
        ) m ON true
        WHERE c.current_revision_id IS DISTINCT FROM m.latest
        """
    )
    return [
        Divergence(
            case_id=row[0],
            code=DivergenceCode.REVISION_POINTER,
            detail=f"case points at revision {row[1]}, latest published is {row[2]}",
        )
        for row in cursor.fetchall()
    ]


def check_content_hashes(cursor: psycopg.Cursor) -> list[Divergence]:
    """Gate records against the revision hash they were taken on (`14` §10.2).

    Both rows carry `content_hash`; a gate record whose hash no longer matches
    its revision means one of the two was rewritten, which is precisely what the
    append-only rules are meant to prevent and what the monitor exists to catch
    if they ever fail.
    """
    cursor.execute(
        """
        SELECT g.case_id, g.id, g.content_hash, r.content_hash
        FROM gate_record g
        JOIN dossier_revision r ON r.id = g.revision_id
        WHERE g.content_hash IS DISTINCT FROM r.content_hash
        """
    )
    return [
        Divergence(
            case_id=row[0],
            code=DivergenceCode.CONTENT_HASH,
            detail=f"gate_record {row[1]} hash {row[2]} disagrees with revision hash {row[3]}",
        )
        for row in cursor.fetchall()
    ]


# `14` §10.2 names a fourth comparison — the cached counter against its view.
# It is NOT implemented here and is not silently treated as passing: `case_record`
# holds no counter cache column, and `tr_return_counter` exists only as a view,
# so there is nothing to compare yet. The cache and this check belong to TB-08
# (`PLS-074` п. 6). Adding a column here to have something to compare would be
# inventing schema to satisfy a checklist.
UNIMPLEMENTED_CHECKS = ("counter cache vs tr_return_counter view — owned by TB-08",)

CHECKS = (
    check_projection_against_ledger,
    check_revision_pointer,
    check_content_hashes,
)


def scan(cursor: psycopg.Cursor) -> list[Divergence]:
    """Run every implemented check and return what disagrees."""
    found: list[Divergence] = []
    for check in CHECKS:
        found.extend(check(cursor))
    return found


def scan_and_hold(connection: psycopg.Connection) -> list[Divergence]:
    """Scan, then put each diverging case under hold (`20` §2.2, `14` §10.2).

    A case already held is skipped rather than reported twice: the operator is
    working on it, and a second notification would say nothing new.
    """
    with connection.cursor() as cursor:
        divergences = scan(cursor)

    held: list[Divergence] = []
    for divergence in divergences:
        try:
            enter_diagnostic_hold(
                connection,
                divergence.case_id,
                reason=divergence.as_reason(),
                actor_type="system",
                actor_id="invariant-monitor",
                divergence_code=divergence.code,
            )
        except HoldAlreadyActive:
            continue
        held.append(divergence)
    return held


__all__ = [
    "CHECKS",
    "UNIMPLEMENTED_CHECKS",
    "Divergence",
    "check_content_hashes",
    "check_projection_against_ledger",
    "check_revision_pointer",
    "scan",
    "scan_and_hold",
]

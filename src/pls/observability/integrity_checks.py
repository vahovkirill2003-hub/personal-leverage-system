"""The comparisons of `14` §10.2, as functions both the monitor and the hold use.

They live apart from either caller because both need them and neither owns
them: the monitor runs them to find a divergence, and `ExitDiagnosticHold` runs
them again to establish that it is gone (`17 v0.3` §5). Keeping them here is
what lets the exit gate exist without a circular import between the two.

Every check takes an optional `case_id`. Scoping matters: the monitor scans the
whole schema, while the hold commands re-check exactly the case they hold, in
the same transaction that holds it.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

import psycopg


class DivergenceCode(enum.StrEnum):
    """The closed set of divergences an automatic hold may cite (`14` §10.2).

    An automatic actor may not invent a reason: the integrity job compares
    exactly these things, so anything else arriving from an automatic path is a
    defect of the caller rather than a novel finding.
    """

    PROJECTION_VS_LEDGER = "PROJECTION_VS_LEDGER"
    REVISION_POINTER = "REVISION_POINTER"
    CONTENT_HASH = "CONTENT_HASH"


@dataclass(frozen=True)
class Divergence:
    """One disagreement found between two canonical records."""

    case_id: UUID
    code: DivergenceCode
    detail: str

    def as_reason(self) -> str:
        return self.detail


def _scope(case_id: UUID | None) -> tuple[str, tuple[object, ...]]:
    """Build the optional single-case filter shared by every check."""
    if case_id is None:
        return "", ()
    return " AND c.id = %s", (case_id,)


def check_projection_against_ledger(
    cursor: psycopg.Cursor, case_id: UUID | None = None
) -> list[Divergence]:
    """`case` against its last `state_transition` — version and state (`14` §10.2).

    A case with **no** transitions at all is a divergence, not an exemption.
    The creation protocol `17 v0.3` §3.7 шаг 4 writes the `case` row, its
    `CASE_SUBMITTED` event and the genesis transition in one atomic commit, so a
    stored case without any ledger row cannot be a case midway through
    creation — it is a case whose ledger was lost. Treating it as clean was the
    more dangerous reading: the join simply dropped it, the monitor never
    reported it, and a hold on such a case could be lifted after a single
    `RegisterDefect`, because the exit gate re-runs this very check.
    """
    clause, params = _scope(case_id)
    cursor.execute(
        f"""
        SELECT c.id, c.current_state, c.case_version, t.to_state, t.case_version_after
        FROM case_record c
        LEFT JOIN LATERAL (
          SELECT to_state, case_version_after
          FROM state_transition
          WHERE case_id = c.id
          ORDER BY case_version_after DESC
          LIMIT 1
        ) t ON true
        WHERE (t.case_version_after IS NULL
               OR c.current_state IS DISTINCT FROM t.to_state
               OR c.case_version IS DISTINCT FROM t.case_version_after){clause}
        """,
        params,
    )
    return [
        Divergence(
            case_id=row[0],
            code=DivergenceCode.PROJECTION_VS_LEDGER,
            detail=(
                f"projection {row[1]}@{row[2]} has no ledger transitions at all; "
                "the genesis transition of `17 v0.3` §3.7 is missing, so the ledger is lost"
                if row[4] is None
                else f"projection {row[1]}@{row[2]} disagrees with ledger {row[3]}@{row[4]}"
            ),
        )
        for row in cursor.fetchall()
    ]


def check_revision_pointer(cursor: psycopg.Cursor, case_id: UUID | None = None) -> list[Divergence]:
    """`current_revision_id` against the highest published revision (`14` §10.2)."""
    clause, params = _scope(case_id)
    cursor.execute(
        f"""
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
        WHERE c.current_revision_id IS DISTINCT FROM m.latest{clause}
        """,
        params,
    )
    return [
        Divergence(
            case_id=row[0],
            code=DivergenceCode.REVISION_POINTER,
            detail=f"case points at revision {row[1]}, latest published is {row[2]}",
        )
        for row in cursor.fetchall()
    ]


def check_content_hashes(cursor: psycopg.Cursor, case_id: UUID | None = None) -> list[Divergence]:
    """Gate records against the revision hash they were taken on (`14` §10.2).

    Both rows carry `content_hash`; a gate record whose hash no longer matches
    its revision means one of the two was rewritten, which is what the
    append-only rules exist to prevent and what this check exists to catch if
    they ever fail.
    """
    clause, params = _scope(case_id)
    cursor.execute(
        f"""
        SELECT c.id, g.id, g.content_hash, r.content_hash
        FROM gate_record g
        JOIN case_record c ON c.id = g.case_id
        JOIN dossier_revision r ON r.id = g.revision_id
        WHERE g.content_hash IS DISTINCT FROM r.content_hash{clause}
        """,
        params,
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
# It is NOT implemented and is not silently treated as passing: `case_record`
# holds no counter cache column, and `tr_return_counter` exists only as a view,
# so there is nothing to compare yet. The cache and this check belong to TB-08
# (`PLS-074` п. 6). Adding a column here to have something to compare would be
# inventing schema to satisfy a checklist.
UNIMPLEMENTED_CHECKS = ("counter cache vs tr_return_counter view — owned by TB-08",)

Check = Callable[..., list[Divergence]]

CHECKS: tuple[Check, ...] = (
    check_projection_against_ledger,
    check_revision_pointer,
    check_content_hashes,
)


def scan(cursor: psycopg.Cursor, case_id: UUID | None = None) -> list[Divergence]:
    """Run every implemented check and return what disagrees.

    With a `case_id` the scan is scoped to one case, which is the form the hold
    commands use inside their own transaction.
    """
    found: list[Divergence] = []
    for check in CHECKS:
        found.extend(check(cursor, case_id))
    return found


__all__ = [
    "CHECKS",
    "UNIMPLEMENTED_CHECKS",
    "Check",
    "Divergence",
    "DivergenceCode",
    "check_content_hashes",
    "check_projection_against_ledger",
    "check_revision_pointer",
    "scan",
]

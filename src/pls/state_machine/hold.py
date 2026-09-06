"""Diagnostic hold lifecycle and the recovery contour (`17 v0.3` §5, §3.9).

A hold is administrative: it creates no state, no product status and no
`state_transition` (`17 v0.3` §5). It therefore does not advance the
projection, and setting it leaves `case_version` untouched — `PLS-075` and the
database rule of `14 v0.4` §5 п. 15 say so together, so neither the code nor
the schema can drift from the model on its own.

The commands here are the only writes admitted while a hold is active, besides
the four exceptions `17 v0.3` §5 names (`ExitDiagnosticHold`, read-only
diagnostics, `RegisterLateEvidence` on terminal cases, and `FireTimer` in its
materialize-without-transition mode). Everything else is refused by
`apply_transition`, which has no exemption flag to pass.
"""

from __future__ import annotations

import enum
import hashlib
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

import psycopg

from pls.event_ledger import EventRecord, append_event
from pls.ids import uuid7
from pls.state_machine import (
    STATUS_STATES,
    TERMINAL_STATES,
    CaseFacts,
    OutboxIntent,
    TransitionRejected,
    load_case_facts,
)


class DivergenceCode(enum.StrEnum):
    """The closed set of divergences an automatic hold may cite (`14` §10.2).

    An automatic actor may not invent a reason: the recovery job compares
    exactly these things, so anything else arriving from an automatic path is a
    defect of the caller rather than a novel finding.
    """

    PROJECTION_VS_LEDGER = "PROJECTION_VS_LEDGER"
    REVISION_POINTER = "REVISION_POINTER"
    CONTENT_HASH = "CONTENT_HASH"


class HoldRejected(TransitionRejected):
    """A hold command was refused; no partial effect is committed."""


class HoldAlreadyActive(HoldRejected):
    """`EnterDiagnosticHold` on a case already held."""


class HoldNotActive(HoldRejected):
    """A command that only exists inside a hold was issued outside one."""


class LedgerBehindProjection(HoldRejected):
    """`RecomputeProjection` refused: the ledger cannot repair this case.

    The projection stands at or beyond the ledger's last transition, so bringing
    it to the ledger would lower `case_version`. That is not a recomputation but
    a loss of ledger rows, and it belongs to the restore procedure `21` §3
    (`17 v0.3` §3.9, `PLS-073`).
    """


@dataclass(frozen=True)
class HoldOutcome:
    """What a committed hold command produced."""

    case_id: UUID
    event_id: UUID
    case_version: int
    notification_id: str


def _informational(case_id: UUID, event_id: UUID, kind: str) -> OutboxIntent:
    """Build the informational notification `17 v0.3` §5 makes mandatory.

    Entry and exit both notify Кирилл with the reason; decision messages are
    never issued while a hold is active, which is why the kind is fixed here
    rather than taken from the caller.
    """
    return OutboxIntent(
        logical_notification_id=f"hold:{kind}:{event_id}",
        kind="informational",
        payload_ref=f"hold/{kind}/{case_id}",
    )


def _append_outbox(
    cursor: psycopg.Cursor, case_id: UUID, event_id: UUID, intent: OutboxIntent
) -> None:
    cursor.execute(
        """
        INSERT INTO outbox
          (id, logical_notification_id, case_id, kind, payload_ref, created_tx_event_id)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            intent.id,
            intent.logical_notification_id,
            case_id,
            intent.kind,
            intent.payload_ref,
            event_id,
        ),
    )


def enter_diagnostic_hold(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    reason: str,
    actor_type: str = "system",
    actor_id: str | None = None,
    divergence_code: DivergenceCode | None = None,
) -> HoldOutcome:
    """Put a case under diagnostic hold (`17 v0.3` §5, command `EnterDiagnosticHold`).

    `reason` is mandatory and becomes the payload of the event whose id is
    stored in `case_record.reason_event_id`: the specification requires the hold
    to record *what* divergence was found, so a hold without a reason cannot be
    expressed here at all.

    An automatic entry must additionally name a `divergence_code` from the
    closed set of `14` §10.2. A human admin may enter a hold for a reason the
    monitor cannot compute, and passes none.
    """
    if not reason.strip():
        raise HoldRejected("reason must not be empty")
    if actor_type == "system" and divergence_code is None:
        raise HoldRejected("an automatic hold must cite a divergence code from `14` §10.2")

    with connection.transaction():
        with connection.cursor() as cursor:
            facts = load_case_facts(cursor, case_id)
            if facts.diagnostic_hold:
                raise HoldAlreadyActive(f"case {case_id} is already under diagnostic hold")

            payload = reason if divergence_code is None else f"{divergence_code}: {reason}"
            event_id = append_event(
                cursor,
                EventRecord(
                    type="DIAGNOSTIC_HOLD_ENTERED",
                    actor_type=actor_type,
                    case_id=case_id,
                    actor_id=actor_id,
                    payload_ref=payload,
                ),
            )
            # Hold-only update: `case_version` deliberately absent from the SET
            # list.  The database rule (`14 v0.4` §5 п. 15) admits this exact
            # shape and refuses it the moment any other column joins in.
            cursor.execute(
                "UPDATE case_record SET diagnostic_hold = true, reason_event_id = %s WHERE id = %s",
                (event_id, case_id),
            )
            intent = _informational(case_id, event_id, "entered")
            _append_outbox(cursor, case_id, event_id, intent)

    return HoldOutcome(case_id, event_id, facts.case_version, intent.logical_notification_id)


def exit_diagnostic_hold(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    resolution: str,
    actor_type: str = "admin",
    actor_id: str | None = None,
) -> HoldOutcome:
    """Lift a hold (`17 v0.3` §5, command `ExitDiagnosticHold`).

    `resolution` records what was corrected and by which event, as the trace
    requirement of §5 demands. The command does not verify that the divergence
    is gone: that judgement belongs to the operator following `21` §4, and a
    machine claiming to have verified it would be asserting more than it knows.
    """
    if not resolution.strip():
        raise HoldRejected("resolution must not be empty")

    with connection.transaction():
        with connection.cursor() as cursor:
            facts = load_case_facts(cursor, case_id)
            if not facts.diagnostic_hold:
                raise HoldNotActive(f"case {case_id} is not under diagnostic hold")

            event_id = append_event(
                cursor,
                EventRecord(
                    type="DIAGNOSTIC_HOLD_EXITED",
                    actor_type=actor_type,
                    case_id=case_id,
                    actor_id=actor_id,
                    causation_id=facts.reason_event_id,
                    payload_ref=resolution,
                ),
            )
            cursor.execute(
                "UPDATE case_record SET diagnostic_hold = false, reason_event_id = NULL"
                " WHERE id = %s",
                (case_id,),
            )
            intent = _informational(case_id, event_id, "exited")
            _append_outbox(cursor, case_id, event_id, intent)

    return HoldOutcome(case_id, event_id, facts.case_version, intent.logical_notification_id)


def _require_active_hold(cursor: psycopg.Cursor, case_id: UUID) -> CaseFacts:
    """Recovery commands exist only inside a hold (`17 v0.3` §3.9, шаг 3).

    This is the inverse of step 3 of the transition protocol: there, a hold
    refuses the command; here, its absence does. Outside a hold there is nothing
    to compensate, and a recovery command must not become an ordinary write path.
    """
    facts = load_case_facts(cursor, case_id)
    if not facts.diagnostic_hold:
        raise HoldNotActive(
            f"case {case_id} is not under diagnostic hold; recovery commands do not apply"
        )
    return facts


def recompute_projection(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    actor_type: str = "admin",
    actor_id: str | None = None,
) -> HoldOutcome:
    """Bring the projection up to the ledger (`17 v0.3` §1.2, §3.9).

    The ledger is the source and is never written: this function reads
    `state_transition` and `dossier_revision` and updates `case_record` alone.

    It repairs one direction only. If the ledger's last version does not exceed
    the projection's, the ledger has lost rows, and no algorithm derives the
    projection from a truth that is missing — that is `LedgerBehindProjection`
    and the restore procedure `21` §3.
    """
    with connection.transaction():
        with connection.cursor() as cursor:
            facts = _require_active_hold(cursor, case_id)

            cursor.execute(
                """
                SELECT to_state, case_version_after
                FROM state_transition
                WHERE case_id = %s
                ORDER BY case_version_after DESC
                LIMIT 1
                """,
                (case_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise LedgerBehindProjection(
                    f"case {case_id} has no transitions; the projection cannot be derived"
                )
            to_state, ledger_version = row
            if ledger_version <= facts.case_version:
                raise LedgerBehindProjection(
                    f"ledger stands at {ledger_version}, projection at {facts.case_version}: "
                    "restore procedure `21` §3 applies, not a compensating command"
                )

            cursor.execute(
                """
                SELECT r.id
                FROM dossier_revision r
                JOIN dossier d ON d.id = r.dossier_id
                WHERE d.case_id = %s AND r.published_at IS NOT NULL
                ORDER BY r.revision_number DESC
                LIMIT 1
                """,
                (case_id,),
            )
            revision = cursor.fetchone()
            revision_id = revision[0] if revision else None

            event_id = append_event(
                cursor,
                EventRecord(
                    type="PROJECTION_RECOMPUTED",
                    actor_type=actor_type,
                    case_id=case_id,
                    actor_id=actor_id,
                    causation_id=facts.reason_event_id,
                    payload_ref=(
                        f"{facts.current_state}@{facts.case_version}->{to_state}@{ledger_version}"
                    ),
                ),
            )
            status = to_state if to_state in STATUS_STATES else None
            terminal = to_state in TERMINAL_STATES
            cursor.execute(
                """
                UPDATE case_record
                SET current_state = %s,
                    current_status = %s,
                    case_version = %s,
                    current_revision_id = COALESCE(%s, current_revision_id),
                    terminal_locked_at = CASE WHEN %s AND terminal_locked_at IS NULL
                                              THEN now() ELSE terminal_locked_at END
                WHERE id = %s
                """,
                (to_state, status, ledger_version, revision_id, terminal, case_id),
            )

    return HoldOutcome(case_id, event_id, ledger_version, "")


def register_defect(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    defect_class: str,
    criterion: str,
    rationale: str,
    affected_refs: str = "[]",
    actor_type: str = "admin",
    actor_id: str | None = None,
) -> UUID:
    """Record a defect on its own (`17 v0.3` §1.2, command `RegisterDefect`).

    A defect no longer needs a gate to exist: `CommitGateRecord` still produces
    them, but recovery must be able to record the cause it found without opening
    a gate attempt it has no business opening.
    """
    with connection.transaction():
        with connection.cursor() as cursor:
            facts = _require_active_hold(cursor, case_id)
            defect_id = uuid7()
            event_id = append_event(
                cursor,
                EventRecord(
                    type="DEFECT_REGISTERED",
                    actor_type=actor_type,
                    case_id=case_id,
                    actor_id=actor_id,
                    causation_id=facts.reason_event_id,
                    payload_ref=rationale,
                ),
            )
            cursor.execute(
                """
                INSERT INTO defect
                  (id, case_id, source_gate_record_id, class, criterion,
                   affected_refs, status_current)
                VALUES (%s, %s, NULL, %s, %s, %s::jsonb, 'open')
                """,
                (defect_id, case_id, defect_class, criterion, affected_refs),
            )
            del event_id
    return defect_id


class ObjectLoader(Protocol):
    """Fetches an object by key and returns its bytes.

    The storage adapter itself belongs to TB-26; the command contract does not,
    so the loader is injected and the hash discipline below is enforced here.
    """

    def __call__(self, object_key: str) -> bytes: ...


@dataclass(frozen=True)
class ReloadOutcome:
    artifact_id: UUID
    object_key: str
    content_hash: str
    event_id: UUID = field(default_factory=uuid7)


def reload_evidence_object(
    connection: psycopg.Connection,
    case_id: UUID,
    artifact_id: UUID,
    *,
    loader: ObjectLoader,
    actor_type: str = "admin",
    actor_id: str | None = None,
) -> ReloadOutcome:
    """Restore a lost or corrupted object (`17 v0.3` §1.2, §3.9).

    The canonical hash is the one already recorded. The reloaded bytes are
    hashed and compared against it, and a mismatch aborts the transaction: a
    divergence of content hash is repaired by restoring the object, never by
    rewriting the expected value. The `artifact` and `evidence` rows are read
    and never modified.
    """
    with connection.transaction():
        with connection.cursor() as cursor:
            facts = _require_active_hold(cursor, case_id)
            cursor.execute(
                "SELECT object_key, sha256 FROM artifact WHERE id = %s",
                (artifact_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise HoldRejected(f"artifact {artifact_id} does not exist")
            object_key, expected_hash = row

            actual = hashlib.sha256(loader(object_key)).hexdigest()
            if actual != expected_hash:
                raise HoldRejected(
                    f"reloaded object hashes to {actual}, canonical hash is {expected_hash}"
                )

            event_id = append_event(
                cursor,
                EventRecord(
                    type="EVIDENCE_OBJECT_RELOADED",
                    actor_type=actor_type,
                    case_id=case_id,
                    actor_id=actor_id,
                    causation_id=facts.reason_event_id,
                    payload_ref=object_key,
                ),
            )

    return ReloadOutcome(artifact_id, object_key, expected_hash, event_id)


__all__ = [
    "DivergenceCode",
    "HoldAlreadyActive",
    "HoldNotActive",
    "HoldOutcome",
    "HoldRejected",
    "LedgerBehindProjection",
    "ObjectLoader",
    "ReloadOutcome",
    "enter_diagnostic_hold",
    "exit_diagnostic_hold",
    "recompute_projection",
    "register_defect",
    "reload_evidence_object",
]

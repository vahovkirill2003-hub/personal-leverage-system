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
`_apply_transition`, which has no exemption flag to pass.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

import psycopg

from pls.event_ledger import EventRecord, append_event
from pls.ids import uuid7
from pls.observability.integrity_checks import Divergence, DivergenceCode, scan
from pls.state_machine import (
    STATUS_STATES,
    TERMINAL_STATES,
    CaseFacts,
    OutboxIntent,
    TransitionRejected,
    VersionConflict,
    load_case_facts,
)

#: Re-establishes the reason for a hold inside its own transaction, after the
#: row lock. It returns the divergence to cite, or None when there is no longer
#: one and the hold must not be placed.
#:
#: It returns the divergence rather than a boolean on purpose. An unlocked scan
#: and the write that follows it can straddle another writer: the case may end
#: up diverging for a *different* reason than the one first seen, and a hold
#: that cited the stale code and facts would be correct to exist and wrong
#: about why — the worst kind of record to hand an operator opening a
#: diagnostic view.
ReasonUnderLock = Callable[[psycopg.Cursor, CaseFacts], Divergence | None]


class HoldRejected(TransitionRejected):
    """A hold command was refused; no partial effect is committed."""


class HoldAlreadyActive(HoldRejected):
    """`EnterDiagnosticHold` on a case already held."""


class HoldNotActive(HoldRejected):
    """A command that only exists inside a hold was issued outside one."""


class DivergenceResolved(HoldRejected):
    """The divergence was gone by the time the hold transaction took the lock.

    Between an unlocked scan and the write, another writer may legitimately
    bring the case back into agreement. Holding it then would block a healthy
    case on a stale reading, so the command is refused instead.
    """


class DivergenceUnresolved(HoldRejected):
    """`ExitDiagnosticHold` refused: the case still diverges.

    `17 v0.3` §5 admits the exit only after the divergence has been removed by
    compensating commands. Lifting the hold while it stands would unblock a case
    whose projection is known to be wrong, for the whole window until the next
    scan.
    """


class NothingCompensated(HoldRejected):
    """`ExitDiagnosticHold` refused: this hold episode ran no recovery command.

    §5 requires the trace to name what was corrected and by which event. A hold
    lifted without a single compensating command has nothing to name.
    """


class LedgerBehindProjection(HoldRejected):
    """`RecomputeProjection` refused: the ledger cannot repair this case.

    The projection stands at or beyond the ledger's last transition, so bringing
    it to the ledger would lower `case_version`. That is not a recomputation but
    a loss of ledger rows, and it belongs to the restore procedure `21` §3
    (`17 v0.3` §3.9, `PLS-073`).
    """


@dataclass(frozen=True)
class HoldOutcome:
    """What a committed hold command produced.

    `divergence` carries the reason actually recorded — for an automatic hold
    that is the one re-established under the lock, not the one an earlier scan
    reported.
    """

    case_id: UUID
    event_id: UUID
    case_version: int
    notification_id: str
    divergence: Divergence | None = None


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
    reason: str = "",
    actor_type: str = "system",
    actor_id: str | None = None,
    divergence_code: DivergenceCode | None = None,
    reason_under_lock: ReasonUnderLock | None = None,
) -> HoldOutcome:
    """Put a case under diagnostic hold (`17 v0.3` §5, command `EnterDiagnosticHold`).

    A reason is mandatory and becomes the payload of the event whose id is
    stored in `case_record.reason_event_id`: the specification requires the hold
    to record *what* divergence was found, so a hold without a reason cannot be
    expressed here at all. It arrives one of two ways.

    An admin passes `reason` directly, for a divergence the monitor cannot
    compute; an automatic entry must additionally cite a `divergence_code` from
    the closed set of `14` §10.2.

    An automatic caller instead passes `reason_under_lock`, which re-establishes
    the divergence after the row lock, inside the transaction that writes the
    hold, and **supplies the reason that is recorded**. Between an unlocked scan
    and this write another writer may have repaired the case — or broken it
    differently — so a reason carried in from the earlier read could describe a
    divergence that no longer exists. Passing it makes `reason` and
    `divergence_code` unnecessary and forbidden.
    """
    if reason_under_lock is not None:
        if reason or divergence_code is not None:
            raise HoldRejected(
                "reason_under_lock supplies the reason; do not pass a stale one alongside it"
            )
    else:
        if not reason.strip():
            raise HoldRejected("reason must not be empty")
        if actor_type == "system" and divergence_code is None:
            raise HoldRejected("an automatic hold must cite a divergence code from `14` §10.2")

    with connection.transaction():
        with connection.cursor() as cursor:
            facts = load_case_facts(cursor, case_id)
            if facts.diagnostic_hold:
                raise HoldAlreadyActive(f"case {case_id} is already under diagnostic hold")

            divergence: Divergence | None = None
            if reason_under_lock is not None:
                divergence = reason_under_lock(cursor, facts)
                if divergence is None:
                    raise DivergenceResolved(
                        f"case {case_id} no longer diverges; the hold is not placed"
                    )
                code, detail = divergence.code, divergence.detail
            else:
                code, detail = divergence_code, reason

            payload = detail if code is None else f"{code}: {detail}"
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

    return HoldOutcome(
        case_id, event_id, facts.case_version, intent.logical_notification_id, divergence
    )


RECOVERY_EVENT_TYPES = (
    "PROJECTION_RECOMPUTED",
    "EVIDENCE_OBJECT_RELOADED",
    "DEFECT_REGISTERED",
)


def _compensating_event_of_this_episode(cursor: psycopg.Cursor, facts: CaseFacts) -> UUID | None:
    """Find a recovery command executed within the current hold episode.

    Episode membership is not a matter of time but of causation: every recovery
    command carries `causation_id = reason_event_id` of the hold it ran under
    (§3.9 шаг 6), so an event from a previous, already-lifted hold cannot be
    mistaken for this one's.
    """
    cursor.execute(
        """
        SELECT id
        FROM event
        WHERE case_id = %s
          AND causation_id = %s
          AND type = ANY(%s)
        ORDER BY id DESC
        LIMIT 1
        """,
        (facts.case_id, facts.reason_event_id, list(RECOVERY_EVENT_TYPES)),
    )
    row = cursor.fetchone()
    return None if row is None else row[0]


def exit_diagnostic_hold(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    resolution: str,
    actor_type: str = "admin",
    actor_id: str | None = None,
) -> HoldOutcome:
    """Lift a hold (`17 v0.3` §5, command `ExitDiagnosticHold`).

    §5 admits the exit only "после устранения расхождения compensating-командами
    §1.2 … в trace — что исправлено и каким событием". Both halves are enforced
    here, inside the transaction that lifts the hold:

    1. every machine-checkable invariant of `14` §10.2 is re-run for this case
       and must come back clean. This is not the machine over-claiming: those
       comparisons *are* the definition of divergence, and re-running them is
       recomputing the predicate that created the hold. An operator's own
       reason, cited by an admin hold outside that closed set, cannot be
       re-computed — but the machine checks still can, and are;
    2. at least one recovery command must have run in this episode, and its
       event id is recorded on the exit event, so the trace names what was
       corrected and by which event rather than describing it in prose.

    Without both gates the exit would unblock a case whose projection is still
    wrong, for the entire window until the next scan.
    """
    if not resolution.strip():
        raise HoldRejected("resolution must not be empty")

    with connection.transaction():
        with connection.cursor() as cursor:
            facts = load_case_facts(cursor, case_id)
            if not facts.diagnostic_hold:
                raise HoldNotActive(f"case {case_id} is not under diagnostic hold")

            remaining = scan(cursor, case_id)
            if remaining:
                raise DivergenceUnresolved(
                    f"case {case_id} still diverges: " + "; ".join(d.detail for d in remaining)
                )

            corrected_by = _compensating_event_of_this_episode(cursor, facts)
            if corrected_by is None:
                raise NothingCompensated(
                    f"no recovery command ran in this hold of case {case_id}; "
                    "§5 requires the trace to name what was corrected and by which event"
                )

            event_id = append_event(
                cursor,
                EventRecord(
                    type="DIAGNOSTIC_HOLD_EXITED",
                    actor_type=actor_type,
                    case_id=case_id,
                    actor_id=actor_id,
                    causation_id=corrected_by,
                    payload_ref=f"corrected_by={corrected_by}; {resolution}",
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


def _load_for_recovery(
    cursor: psycopg.Cursor, case_id: UUID, expected_case_version: int
) -> CaseFacts:
    """Steps 1-3 of the recovery commit protocol (`17 v0.3` §3.9).

    Step 2 checks `expected_case_version` **against the projection**, not
    against the ledger: the operator submits the command from what the
    diagnostic view showed them, and a command formed on a stale reading must be
    refused rather than reinterpreted. The row lock serialises execution but
    says nothing about what the operator saw, so it is not a substitute for the
    check.

    Step 3 is the inverse of step 3 of the transition protocol: there, an active
    hold refuses the command; here, its absence does. Outside a hold there is
    nothing to compensate, and a recovery command must not become an ordinary
    write path.
    """
    facts = load_case_facts(cursor, case_id)
    if facts.case_version != expected_case_version:
        raise VersionConflict(expected_case_version, facts)
    if not facts.diagnostic_hold:
        raise HoldNotActive(
            f"case {case_id} is not under diagnostic hold; recovery commands do not apply"
        )
    return facts


def recompute_projection(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    expected_case_version: int,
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
            facts = _load_for_recovery(cursor, case_id, expected_case_version)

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
            # The transition protocol releases the slot in the same commit that
            # makes the case terminal (`14 v0.5` §3.1). A projection that lagged
            # behind a terminal ledger row never ran that release, so bringing
            # the case to the ledger without deleting the slot would leave a
            # terminal case holding the single-user slot: no later command can
            # free it, because the restored case is locked.
            if terminal:
                cursor.execute("DELETE FROM active_experiment_slot WHERE case_id = %s", (case_id,))

    return HoldOutcome(case_id, event_id, ledger_version, "")


def register_defect(
    connection: psycopg.Connection,
    case_id: UUID,
    *,
    expected_case_version: int,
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
            facts = _load_for_recovery(cursor, case_id, expected_case_version)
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
    expected_case_version: int,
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
            facts = _load_for_recovery(cursor, case_id, expected_case_version)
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
    "RECOVERY_EVENT_TYPES",
    "DivergenceCode",
    "DivergenceResolved",
    "DivergenceUnresolved",
    "HoldAlreadyActive",
    "HoldNotActive",
    "HoldOutcome",
    "HoldRejected",
    "LedgerBehindProjection",
    "NothingCompensated",
    "ObjectLoader",
    "ReasonUnderLock",
    "ReloadOutcome",
    "enter_diagnostic_hold",
    "exit_diagnostic_hold",
    "recompute_projection",
    "register_defect",
    "reload_evidence_object",
]

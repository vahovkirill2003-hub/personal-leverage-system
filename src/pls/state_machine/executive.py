"""Executive API — the one public way to run a rule of `03` (`17 v0.4` §§3.1–3.8).

`execute_trigger` is that entry point, for **every** outcome kind of the
catalogue, including the ones that create no transition: an administrative
disposition and a late-evidence annotation are executed here too, and the
protocol that commits them differs by the resolved rule's kind (§3.2).

**What the caller cannot say.** The signature carries no target state, no guard
list and no rule id (§3.1). The target is computed by the routing predicate of
the resolved rule, the guards come from the rule, and the rule comes from the
resolver. A payload field outside the command's schema rejects the whole input
rather than being ignored: silent tolerance of an unexpected field is how a
caller-supplied target would eventually arrive.

**Where the authoritative context comes from.** Everything a rule branches on is
read from canonical rows *after* the row lock (§3.3 step 4). Projections,
caches, model output and the payload are not authoritative. The loader is the
only place allowed to answer questions like "was this expense authorised" — and
it answers them about *this* expense, not about the case in general.

**What stays private.** The function that applies an effect bundle takes an
already-resolved rule and an already-computed bundle. It is not exported beyond
the state machine module and no application code may reach past it: that is
checked by a contract test on the public surface and by the `SM-APP-01`
guardrail scan over the code base (§7.1), not by convention.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

import psycopg

from pls.event_ledger import (
    ACTOR_TYPES,
    EventRecord,
    StateTransitionRecord,
    append_event,
    append_state_transition,
)
from pls.ids import uuid7
from pls.state_machine import (
    STATUS_STATES,
    TERMINAL_STATES,
    CaseFacts,
    DiagnosticHoldActive,
    GuardOutcome,
    GuardRejected,
    TerminalLocked,
    TransitionRejected,
    VersionConflict,
    load_case_facts,
    serialize_guard_results,
)
from pls.state_machine.context import ResolutionContext
from pls.state_machine.resolver import NoRuleApplies, Resolution, resolve
from pls.state_machine.rules import OutcomeKind, Rule
from pls.state_machine.triggers import trigger

__all__ = [
    "CaseDismissed",
    "CommandRejected",
    "ExecutionResult",
    "GuardUnavailable",
    "LoaderIncomplete",
    "ProtocolMismatch",
    "TriggerCommand",
    "execute_trigger",
    "expense_is_authorized",
    "load_authoritative_context",
]

#: Fields that never reach the machine from outside, whatever the command
#: (`17 v0.4` §3.1 пп. 1–3). They are listed rather than merely absent from the
#: schemas so that a payload naming one is refused with the reason said out loud.
FORBIDDEN_INPUT_FIELDS = frozenset(
    {"to_state", "target", "target_state", "rule_id", "rule", "guards", "guard_results"}
)


class CommandRejected(TransitionRejected):
    """The input is not admissible; nothing was read and nothing written."""


class ProtocolMismatch(TransitionRejected):
    """The resolved rule's outcome kind has no protocol here.

    `17 v0.4` §3.2: a mismatch between the rule's kind and the applied protocol
    is a refusal, never a fallback to the nearest protocol.
    """


class CaseDismissed(TransitionRejected):
    """The entry was closed administratively; no changing command is admitted.

    `17 v0.4` §3.4: the canonical mark is a `pre_experiment_dismissal` row with
    this `case_id`, read by the loader **first**. The absence of an
    `active_experiment_slot` row is not that mark and is not used here — the
    slot is released on terminal statuses too.
    """


class LoaderIncomplete(TransitionRejected):
    """An authoritative fact this rule needs has no canonical source yet.

    Refused rather than guessed: a fabricated fact would decide a route or a
    guard silently. The message names the task that owns the missing part.
    """


class GuardUnavailable(TransitionRejected):
    """A guard demanded by the resolved rule has no implementation yet.

    Guards belong to the engines of TB-08…TB-10; this layer supplies the
    mechanism and refuses when a verdict cannot be computed, so an unevaluated
    guard can never be silently treated as passed.
    """


@dataclass(frozen=True)
class TriggerCommand:
    """The public input of `execute_trigger` (`17 v0.4` §3.1).

    `case_id` and `expected_case_version` are both absent exactly for creation
    (§3.7), where the case row does not exist yet and there is no version to
    expect. Any other combination is refused.
    """

    trigger_id: str
    actor_type: str
    idempotency_key: str
    case_id: UUID | None = None
    expected_case_version: int | None = None
    actor_id: str | None = None
    payload: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.actor_type not in ACTOR_TYPES:
            raise CommandRejected(f"unknown actor_type: {self.actor_type}")
        if not self.idempotency_key:
            raise CommandRejected("idempotency_key is mandatory (`14` §4)")
        named = FORBIDDEN_INPUT_FIELDS & set(self.payload)
        if named:
            raise CommandRejected(
                "the machine computes these, they are not inputs: " + ", ".join(sorted(named))
            )
        if (self.case_id is None) != (self.expected_case_version is None):
            raise CommandRejected(
                "expected_case_version accompanies case_id and is absent only for creation"
            )


@dataclass(frozen=True)
class ExecutionResult:
    """What a committed execution produced.

    `transition_id` is None for the outcome kinds that write no
    `state_transition`; `case_version_after` equals `case_version_before` for
    the ones that do not advance the projection.
    """

    rule_id: str
    outcome_kind: OutcomeKind
    case_id: UUID
    event_id: UUID
    transition_id: UUID | None
    from_state: str | None
    to_state: str | None
    case_version_before: int
    case_version_after: int
    guard_results_ref: str
    replayed: bool = False


# --- authoritative context loader (§3.3 шаг 4) -----------------------------


def _scalar(cursor: psycopg.Cursor, sql: str, params: tuple[object, ...]) -> object:
    cursor.execute(sql, params)
    row = cursor.fetchone()
    return None if row is None else row[0]


def _latest_event_at(cursor: psycopg.Cursor, case_id: UUID, types: tuple[str, ...]) -> str | None:
    """The most recent of these event types, or None. Used for latch-like facts."""
    return _scalar(  # type: ignore[return-value]
        cursor,
        """
        SELECT type FROM event
        WHERE case_id = %s AND type = ANY(%s)
        ORDER BY occurred_at DESC, id DESC
        LIMIT 1
        """,
        (case_id, list(types)),
    )


def expense_is_authorized(cursor: psycopg.Cursor, case_id: UUID, expense_id: UUID) -> bool:
    """Whether `G10_EXPENSE_AUTHORIZED` holds for **this** expense (`03` §10.2).

    The question is per expense, not per case. `PLS-009` makes every expense
    separately confirmed, so "the case has some authority somewhere" is not an
    answer: the row must carry its own consent and its own authority grant, and
    that grant must belong to the same case as the expense.

    A missing expense row is not authorisation either — it is an unknown expense,
    which cannot have been approved.
    """
    return bool(
        _scalar(
            cursor,
            """
            SELECT EXISTS (
                SELECT 1
                FROM expense e
                JOIN consent c ON c.id = e.consent_id
                JOIN authority_grant g ON g.id = e.authorization_grant_id
                WHERE e.id = %s
                  AND e.case_id = %s
                  AND c.case_id = e.case_id
                  AND g.case_id = e.case_id
                  AND g.consent_id = c.id
                  AND c.revoked_by_consent_id IS NULL
            )
            """,
            (expense_id, case_id),
        )
    )


def load_authoritative_context(
    cursor: psycopg.Cursor,
    facts: CaseFacts,
    *,
    expense_id: UUID | None = None,
    routed_target: str | None = None,
) -> ResolutionContext:
    """Read the facts a rule may branch on, from canonical rows only.

    Runs after the row lock, so what it reads cannot change under the command.
    Every field has a source in the ledger or in a domain table; nothing is
    derived from the current state alone, because states such as
    `REWORK_REQUIRED` are reachable on both sides of the boundaries that matter.
    """
    case_id = facts.case_id

    dismissed = bool(
        _scalar(
            cursor,
            "SELECT EXISTS (SELECT 1 FROM pre_experiment_dismissal WHERE case_id = %s)",
            (case_id,),
        )
    )
    if dismissed:
        raise CaseDismissed(
            f"case {case_id} was closed administratively; changing commands are refused"
        )

    planning_entered = (
        bool(
            _scalar(
                cursor,
                """
            SELECT EXISTS (
                SELECT 1 FROM state_transition
                WHERE case_id = %s AND to_state = 'EXPERIMENT_PLANNING'
            )
            """,
                (case_id,),
            )
        )
        or facts.current_state == "EXPERIMENT_PLANNING"
    )

    first_acceptance = (
        bool(
            _scalar(
                cursor,
                """
            SELECT EXISTS (
                SELECT 1 FROM state_transition
                WHERE case_id = %s AND to_state = 'USER_ACCEPTANCE'
            )
            """,
                (case_id,),
            )
        )
        or facts.current_state == "USER_ACCEPTANCE"
    )

    experiment_started = bool(
        _scalar(
            cursor,
            "SELECT EXISTS (SELECT 1 FROM experiment_anchor WHERE case_id = %s)",
            (case_id,),
        )
    )

    countable_action = bool(
        _scalar(
            cursor,
            "SELECT EXISTS (SELECT 1 FROM external_action WHERE case_id = %s)",
            (case_id,),
        )
    )

    preparation_suspended = (
        _latest_event_at(cursor, case_id, ("PREPARATION_LIMIT_REACHED", "ADDITIONAL_TIME_APPROVED"))
        == "PREPARATION_LIMIT_REACHED"
    )
    workload_suspended = (
        _latest_event_at(
            cursor,
            case_id,
            ("USER_LOAD_LIMIT_REACHED", "USER_ACCEPTED", "RESUMPTION_CONFIRMED"),
        )
        == "USER_LOAD_LIMIT_REACHED"
    )
    deferred_decision = (
        _latest_event_at(
            cursor,
            case_id,
            ("DECISION_DEFERRED", "DECISION_RECORDED", "EXTERNAL_WAIT_STARTED"),
        )
        == "DECISION_DEFERRED"
    )

    return_state = _scalar(
        cursor,
        """
        SELECT from_state FROM state_transition
        WHERE case_id = %s AND to_state IN ('PAUSED_USER', 'PAUSED_EXTERNAL')
        ORDER BY case_version_after DESC
        LIMIT 1
        """,
        (case_id,),
    )

    return ResolutionContext(
        planning_entered=planning_entered,
        first_user_acceptance_entered=first_acceptance,
        experiment_started=experiment_started,
        countable_external_action=countable_action,
        preparation_suspended=preparation_suspended,
        workload_suspended=workload_suspended,
        deferred_decision_pending=deferred_decision,
        counted=False,
        unrecorded_available_data=False,
        expense_involved=expense_id is not None,
        expense_authorized=(
            expense_is_authorized(cursor, case_id, expense_id) if expense_id else False
        ),
        user_acceptance_mode=_scalar(  # type: ignore[arg-type]
            cursor,
            """
            SELECT payload_ref FROM event
            WHERE case_id = %s AND type = 'USER_ACCEPTANCE_MODE_SET'
            ORDER BY occurred_at DESC, id DESC LIMIT 1
            """,
            (case_id,),
        ),
        return_state=return_state if isinstance(return_state, str) else None,
        routed_target=routed_target,
    )


#: Facts no canonical source can answer yet, with the task that owns each.
#: A rule needing one of these is refused by `LoaderIncomplete` rather than
#: executed against a default.
UNRESOLVED_CONTEXT_FIELDS: dict[str, str] = {
    "counted": "G18_COUNTED and the counting rules of `03` §17 — owned by TB-08 and TB-09",
    "unrecorded_available_data": (
        "the `03 v2.2` §9.1 predicate over the evidence register — owned by TB-08"
    ),
}

#: Rules whose resolution depends on a field the loader cannot yet compute.
_RULES_NEEDING_UNRESOLVED: dict[str, str] = {
    "R26": "counted",
    "R27": "counted",
    "R64": "unrecorded_available_data",
}


# --- guards (§3.3 шаг 6) ---------------------------------------------------

#: Guard verdicts this layer can compute from canonical rows on its own. The
#: rest belong to the engines of TB-08…TB-10; a rule demanding one of those is
#: refused by `GuardUnavailable` so that an unevaluated guard is never counted
#: as passed.
GuardVerdict = tuple[bool, str]


def _guard_g27(
    cursor: psycopg.Cursor, facts: CaseFacts, context: ResolutionContext
) -> GuardVerdict:
    """`G27_PRE_EXPERIMENT_DISMISSIBLE`: no external action, expense or obligation.

    The three negatives are read from the domain tables, not asserted by the
    caller. Entering Experiment Planning ends dismissibility outright
    (`PLS-063`), which is why the planning fact is part of the verdict.
    """
    if context.planning_entered:
        return False, "case entered Experiment Planning; the entry is no longer dismissible"
    action = _scalar(
        cursor, "SELECT EXISTS (SELECT 1 FROM external_action WHERE case_id = %s)", (facts.case_id,)
    )
    expense = _scalar(
        cursor, "SELECT EXISTS (SELECT 1 FROM expense WHERE case_id = %s)", (facts.case_id,)
    )
    if action:
        return False, "an external action was performed"
    if expense:
        return False, "an expense exists"
    return True, "no external action, expense or obligation"


def _guard_g26(
    cursor: psycopg.Cursor, facts: CaseFacts, context: ResolutionContext
) -> GuardVerdict:
    """`G26_LATE_EVIDENCE_ONLY`: the case is terminal and stays terminal."""
    if facts.terminal_locked_at is None:
        return False, "late evidence applies to a terminal case only"
    return True, f"case terminal since {facts.terminal_locked_at.isoformat()}"


def _guard_g10(
    cursor: psycopg.Cursor, facts: CaseFacts, context: ResolutionContext
) -> GuardVerdict:
    """`G10_EXPENSE_AUTHORIZED` for the expense named by the command."""
    if not context.expense_involved:
        return False, "no expense was named, so its authorisation cannot be verified"
    if context.expense_authorized:
        return True, "this expense carries its own consent and authority grant"
    return False, "this expense has no consent and authority grant of its own"


GUARD_IMPLEMENTATIONS = {
    "G27_PRE_EXPERIMENT_DISMISSIBLE": _guard_g27,
    "G26_LATE_EVIDENCE_ONLY": _guard_g26,
    "G10_EXPENSE_AUTHORIZED": _guard_g10,
}

#: Which task owns each guard that is not implemented here.
GUARD_OWNERS = {
    "G01_SCOPE": "TB-07",
    "G02_CLARIFIED": "TB-07",
    "G03_MAP_READY": "TB-07",
    "G04_PLAN_READY": "TB-07",
    "G05_DOSSIER_READY": "TB-07",
    "G06_TECH_PASSED": "TB-08",
    "G07_SYSTEM_ACCEPTED": "TB-08",
    "G08_FULL_USER_ACCEPTED": "TB-08",
    "G09_ACTION_AUTHORIZED": "TB-09",
    "G11_PACKAGE_IN_BOUNDS": "TB-09",
    "G12_RESUMPTION_ONLY_ACCEPTED": "TB-08",
    "G13_REPEAT_GATES_COMPLETE": "TB-08",
    "G14_FRESHNESS_CHECKED": "TB-10",
    "G15_EVIDENCE_READY": "TB-08",
    "G16_CLOSURE_COMPLETE": "TB-08",
    "G17_DECISION_UPDATE_COMPLETE": "TB-08",
    "G18_COUNTED": "TB-08",
    "G19_NO_OUTSTANDING_OBLIGATIONS": "TB-09",
    "G20_WITHIN_TIMEBOX": "TB-10",
    "G21_REVIEW_RESOLVED": "TB-08",
    "G22_STOP_JUSTIFIED": "TB-08",
    "G25_INITIAL_REJECTION_ONLY": "TB-08",
    "G28_EXPERIMENT_STARTABLE": "TB-10",
}


def evaluate_guards(
    cursor: psycopg.Cursor,
    rule: Rule,
    facts: CaseFacts,
    context: ResolutionContext,
) -> tuple[GuardOutcome, ...]:
    """Evaluate the guards the resolved rule demands, and only those.

    The requirement resolves into alternative sets (`17 v0.4` §1.3): the command
    passes when every guard of at least one set passes. The first satisfied set
    wins, and its verdicts — not the whole union — are what gets recorded, so
    the record says on which basis the rule was admitted.
    """
    alternatives = rule.guards.alternatives(context)
    if not alternatives:
        raise GuardRejected(
            (GuardOutcome(guard_id="NO_ADMISSIBLE_SET", passed=False, reason="no guard set"),)
        )

    failures: list[GuardOutcome] = []
    for option in alternatives:
        outcomes: list[GuardOutcome] = []
        for guard_id in sorted(option):
            implementation = GUARD_IMPLEMENTATIONS.get(guard_id)
            if implementation is None:
                owner = GUARD_OWNERS.get(guard_id, "an engine task")
                raise GuardUnavailable(
                    f"{rule.id} demands {guard_id}, whose verdict is owned by {owner}"
                )
            passed, reason = implementation(cursor, facts, context)
            outcomes.append(
                GuardOutcome(
                    guard_id=guard_id,
                    passed=passed,
                    reason=reason,
                    facts=(f"case_record:{facts.case_id}@{facts.case_version}",),
                )
            )
        if all(outcome.passed for outcome in outcomes):
            return tuple(outcomes)
        failures.extend(outcomes)
    raise GuardRejected(tuple(failures))


# --- commit protocols (§§3.3–3.7) ------------------------------------------


def _now(cursor: psycopg.Cursor) -> datetime:
    cursor.execute("SELECT now()")
    return cursor.fetchone()[0]  # type: ignore[index]


def _event_type_for(resolution: Resolution, command: TriggerCommand) -> str:
    """The product event written to the ledger for this trigger.

    A technical trigger identifier is not a product event (`17 v0.4` §1.4), so
    what reaches `event.type` is the product event the registry maps it to; a
    technical trigger with no product event of its own is recorded under the
    rule's own identifier rather than under an invented event name.
    """
    entry = trigger(command.trigger_id)
    if entry.product_event:
        return entry.product_event
    return f"RULE_APPLIED_{resolution.rule.id}"


def _apply_transition_bundle(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts,
    resolution: Resolution,
    outcomes: tuple[GuardOutcome, ...],
    moment: datetime,
) -> ExecutionResult:
    """§3.3 — transition protocol for `STATE_TRANSITION` and `SELF_TRANSITION`.

    Private: it takes a resolved rule and computes the bundle itself. There is
    no parameter through which a caller could name a target state or a guard.
    """
    rule = resolution.rule
    to_state = resolution.target if rule.outcome_kind is OutcomeKind.STATE_TRANSITION else None
    if to_state is None:
        to_state = facts.current_state  # self transition: `from_state = to_state`

    guard_results_ref = serialize_guard_results(outcomes)
    event_id = append_event(
        cursor,
        EventRecord(
            type=_event_type_for(resolution, command),
            actor_type=command.actor_type,
            case_id=facts.case_id,
            actor_id=command.actor_id,
            occurred_at=moment,
            payload_ref=f"rule={rule.id};trigger={command.trigger_id}",
        ),
    )
    version_after = facts.case_version + 1
    transition_id = append_state_transition(
        cursor,
        StateTransitionRecord(
            case_id=facts.case_id,
            event_id=event_id,
            from_state=facts.current_state,
            to_state=to_state,
            guard_results_ref=guard_results_ref,
            case_version_before=facts.case_version,
            case_version_after=version_after,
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
            terminal_locked_at = CASE WHEN %s THEN now() ELSE terminal_locked_at END
        WHERE id = %s
        """,
        (to_state, status, version_after, terminal, facts.case_id),
    )
    if terminal:
        cursor.execute("DELETE FROM active_experiment_slot WHERE case_id = %s", (facts.case_id,))
    return ExecutionResult(
        rule_id=rule.id,
        outcome_kind=rule.outcome_kind,
        case_id=facts.case_id,
        event_id=event_id,
        transition_id=transition_id,
        from_state=facts.current_state,
        to_state=to_state,
        case_version_before=facts.case_version,
        case_version_after=version_after,
        guard_results_ref=guard_results_ref,
    )


def _apply_disposition_bundle(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts,
    resolution: Resolution,
    outcomes: tuple[GuardOutcome, ...],
    moment: datetime,
) -> ExecutionResult:
    """§3.4 — non-transition commit for `ADMINISTRATIVE_DISPOSITION`.

    No `state_transition` row, and `case.state`, `case.status` and
    `case.version` are all left alone: the rule does not move the case, it ends
    the handling of an entry (`PLS-063`). The slot is released because the entry
    is finished, not because a status was reached.
    """
    payload = command.payload
    required = ("original_request_ref", "reason", "applied_rule", "actual_system_time_sec")
    missing = [name for name in required if name not in payload]
    if missing:
        raise CommandRejected(
            "administrative dismissal needs its full record (`03` §6): missing "
            + ", ".join(missing)
        )

    guard_results_ref = serialize_guard_results(outcomes)
    event_id = append_event(
        cursor,
        EventRecord(
            type="PRE_EXPERIMENT_DISMISSED",
            actor_type=command.actor_type,
            case_id=facts.case_id,
            actor_id=command.actor_id,
            occurred_at=moment,
            payload_ref=f"rule={resolution.rule.id};trigger={command.trigger_id}",
        ),
    )
    cursor.execute(
        """
        INSERT INTO pre_experiment_dismissal
          (id, case_id, original_request_ref, dismissed_at, stage, reason, applied_rule,
           actual_system_time_sec, user_confirmation_event_id, disposition)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            uuid7(),
            facts.case_id,
            payload["original_request_ref"],
            moment,
            facts.current_state,
            payload["reason"],
            payload["applied_rule"],
            payload["actual_system_time_sec"],
            payload.get("user_confirmation_event_id"),
            "PRE_EXPERIMENT_DISMISSED",
        ),
    )
    cursor.execute("DELETE FROM active_experiment_slot WHERE case_id = %s", (facts.case_id,))
    return ExecutionResult(
        rule_id=resolution.rule.id,
        outcome_kind=resolution.rule.outcome_kind,
        case_id=facts.case_id,
        event_id=event_id,
        transition_id=None,
        from_state=facts.current_state,
        to_state=None,
        case_version_before=facts.case_version,
        case_version_after=facts.case_version,
        guard_results_ref=guard_results_ref,
    )


def _apply_late_evidence_bundle(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts,
    resolution: Resolution,
    outcomes: tuple[GuardOutcome, ...],
    moment: datetime,
) -> ExecutionResult:
    """§3.5 — late-evidence commit for `TERMINAL_ANNOTATION` (invariant I6).

    The row lock serialises; nothing is written to `case_record`. The version is
    checked and deliberately not incremented — that is a property of the rule,
    not a missing concurrency check.
    """
    payload = command.payload
    required = ("provenance", "source", "content_hash", "strength", "captured_at", "rationale")
    missing = [name for name in required if name not in payload]
    if missing:
        raise CommandRejected("late evidence needs its own record: missing " + ", ".join(missing))

    guard_results_ref = serialize_guard_results(outcomes)
    event_id = append_event(
        cursor,
        EventRecord(
            type="LATE_EXTERNAL_RESPONSE_RECEIVED",
            actor_type=command.actor_type,
            case_id=facts.case_id,
            actor_id=command.actor_id,
            occurred_at=moment,
            payload_ref=f"rule={resolution.rule.id};trigger={command.trigger_id}",
        ),
    )
    evidence_id = uuid7()
    cursor.execute(
        """
        INSERT INTO evidence
          (id, case_id, provenance, source, captured_at, content_hash, strength, rationale)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            evidence_id,
            facts.case_id,
            payload["provenance"],
            payload["source"],
            payload["captured_at"],
            payload["content_hash"],
            payload["strength"],
            payload["rationale"],
        ),
    )
    cursor.execute(
        """
        INSERT INTO late_evidence (id, terminal_case_id, evidence_id, received_at)
        VALUES (%s, %s, %s, %s)
        """,
        (uuid7(), facts.case_id, evidence_id, moment),
    )
    return ExecutionResult(
        rule_id=resolution.rule.id,
        outcome_kind=resolution.rule.outcome_kind,
        case_id=facts.case_id,
        event_id=event_id,
        transition_id=None,
        from_state=facts.current_state,
        to_state=None,
        case_version_before=facts.case_version,
        case_version_after=facts.case_version,
        guard_results_ref=guard_results_ref,
    )


def _create_case(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    resolution: Resolution,
    moment: datetime,
) -> ExecutionResult:
    """§3.7 — creation protocol for R01, and the new case of a linked pair.

    There is no `case` row to lock, so serialisation comes from unique
    constraints instead: the receipt under `UNIQUE(command_type,
    idempotency_key)` and the slot under `UNIQUE(user_scope)`. A conflict on the
    receipt is a repeat of the same command, not a second case; a conflict on
    the slot means `G01_SCOPE` is not satisfied and the command is refused.
    """
    payload = command.payload
    required = ("message_ref", "materials_ref", "baseline_ref", "timezone")
    missing = [name for name in required if name not in payload]
    if missing:
        raise CommandRejected("case creation needs its record: missing " + ", ".join(missing))

    case_id = uuid7()
    cursor.execute(
        """
        INSERT INTO case_record
          (id, created_at, current_state, current_status, case_version, depth_level, timezone)
        VALUES (%s, %s, 'INTAKE', NULL, 1, %s, %s)
        """,
        (case_id, moment, payload.get("depth_level", "std"), payload["timezone"]),
    )
    # `03` §3 admits one active experiment at a time, and the slot's primary key
    # says so. A conflict here is not an internal error: it is `G01_SCOPE`
    # unmet, and §3.7 makes that a refusal of this command.
    cursor.execute(
        """
        INSERT INTO active_experiment_slot (user_scope, case_id)
        VALUES ('single-user', %s)
        ON CONFLICT DO NOTHING
        RETURNING case_id
        """,
        (case_id,),
    )
    if cursor.fetchone() is None:
        raise CommandRejected(
            "another case already holds the active experiment slot: `G01_SCOPE` is not satisfied"
        )
    guard_results_ref = serialize_guard_results(())
    event_id = append_event(
        cursor,
        EventRecord(
            type="CASE_SUBMITTED",
            actor_type=command.actor_type,
            case_id=case_id,
            actor_id=command.actor_id,
            occurred_at=moment,
            payload_ref=(
                f"rule={resolution.rule.id};message={payload['message_ref']};"
                f"materials={payload['materials_ref']};baseline={payload['baseline_ref']}"
            ),
        ),
    )
    transition_id = append_state_transition(
        cursor,
        StateTransitionRecord(
            case_id=case_id,
            event_id=event_id,
            from_state=None,
            to_state="INTAKE",
            guard_results_ref=guard_results_ref,
            case_version_before=0,
            case_version_after=1,
        ),
    )
    return ExecutionResult(
        rule_id=resolution.rule.id,
        outcome_kind=resolution.rule.outcome_kind,
        case_id=case_id,
        event_id=event_id,
        transition_id=transition_id,
        from_state=None,
        to_state="INTAKE",
        case_version_before=0,
        case_version_after=1,
        guard_results_ref=guard_results_ref,
    )


def _apply_linked_case_bundle(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts,
    resolution: Resolution,
    outcomes: tuple[GuardOutcome, ...],
    moment: datetime,
) -> ExecutionResult:
    """§3.6 — linked-case commit for `LINKED_CASE_CREATION`.

    The old terminal case is not touched: no state, no status, no version, no
    counting. The new case is created by the creation protocol in the same
    transaction, and nothing is inherited — no grants, no consents, no gate
    records, no return counter (`14` §3, anti-inheritance).
    """
    payload = command.payload
    required = ("old_question_ref", "new_question_ref", "baseline_difference_ref")
    missing = [name for name in required if name not in payload]
    if missing:
        raise CommandRejected("a linked case needs its link record: missing " + ", ".join(missing))

    created = _create_case(cursor, command, resolution, moment)
    cursor.execute(
        """
        INSERT INTO linked_case
          (id, old_case_id, new_case_id, relation_type, old_question_ref, new_question_ref,
           baseline_difference_ref)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            uuid7(),
            facts.case_id,
            created.case_id,
            payload.get("relation_type", "LATE_RESPONSE_REQUIRES_NEW_CASE"),
            payload["old_question_ref"],
            payload["new_question_ref"],
            payload["baseline_difference_ref"],
        ),
    )
    return ExecutionResult(
        rule_id=resolution.rule.id,
        outcome_kind=resolution.rule.outcome_kind,
        case_id=created.case_id,
        event_id=created.event_id,
        transition_id=created.transition_id,
        from_state=None,
        to_state="INTAKE",
        case_version_before=0,
        case_version_after=1,
        guard_results_ref=serialize_guard_results(outcomes),
    )


#: Which private protocol commits each outcome kind (§3.2). A kind absent from
#: this table has no protocol here and is refused rather than approximated.
_PROTOCOLS = {
    OutcomeKind.STATE_TRANSITION: _apply_transition_bundle,
    OutcomeKind.SELF_TRANSITION: _apply_transition_bundle,
    OutcomeKind.ADMINISTRATIVE_DISPOSITION: _apply_disposition_bundle,
    OutcomeKind.TERMINAL_ANNOTATION: _apply_late_evidence_bundle,
    OutcomeKind.LINKED_CASE_CREATION: _apply_linked_case_bundle,
}


def _record_receipt(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    case_id: UUID | None,
    outcome_kind: str,
    outcome_ref: str,
) -> None:
    cursor.execute(
        """
        INSERT INTO command_receipt
          (id, command_type, idempotency_key, case_id, actor_type, outcome_ref, outcome_kind)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            uuid7(),
            command.trigger_id,
            command.idempotency_key,
            case_id,
            command.actor_type,
            outcome_ref,
            outcome_kind,
        ),
    )


def _stored_receipt(cursor: psycopg.Cursor, command: TriggerCommand) -> str | None:
    return _scalar(  # type: ignore[return-value]
        cursor,
        "SELECT outcome_ref FROM command_receipt WHERE command_type = %s AND idempotency_key = %s",
        (command.trigger_id, command.idempotency_key),
    )


def execute_trigger(
    connection: psycopg.Connection,
    command: TriggerCommand,
    *,
    expense_id: UUID | None = None,
    routed_target: str | None = None,
) -> ExecutionResult:
    """Run one rule of `03` — the only public way to do so (`17 v0.4` §3.1).

    `expense_id` names the expense a rule is about, when it is about one; the
    loader then reads *that* expense's authorisation. `routed_target` is the
    target computed by the routing engine from authoritative records — it is
    checked against the rule's own routing predicate and is never accepted as a
    caller's choice of target (`03 v2.2` §9.1 п. 4).

    The whole execution is one transaction. A refusal at any step aborts it, so
    a partial effect cannot be observed.
    """
    trigger(command.trigger_id)  # closed type, before any state is read

    with connection.transaction():
        with connection.cursor() as cursor:
            stored = _stored_receipt(cursor, command)
            if stored is not None:
                rule_id, _, case_ref = stored.partition(";")
                return ExecutionResult(
                    rule_id=rule_id.removeprefix("rule="),
                    outcome_kind=OutcomeKind.STATE_TRANSITION,
                    case_id=UUID(case_ref.removeprefix("case=")),
                    event_id=uuid7(),
                    transition_id=None,
                    from_state=None,
                    to_state=None,
                    case_version_before=0,
                    case_version_after=0,
                    guard_results_ref="",
                    replayed=True,
                )

            moment = _now(cursor)

            if command.case_id is None:
                context = ResolutionContext()
                resolution = resolve(None, command.trigger_id, context)
                if resolution.rule.outcome_kind is not OutcomeKind.STATE_TRANSITION:
                    raise ProtocolMismatch(f"{resolution.rule.id} does not create a case")
                result = _create_case(cursor, command, resolution, moment)
                _record_receipt(
                    cursor,
                    command,
                    result.case_id,
                    "applied",
                    f"rule={result.rule_id};case={result.case_id}",
                )
                return result

            facts = load_case_facts(cursor, command.case_id)
            if facts.case_version != command.expected_case_version:
                raise VersionConflict(command.expected_case_version or 0, facts)
            if facts.diagnostic_hold:
                raise DiagnosticHoldActive(f"case {facts.case_id} is under diagnostic hold")

            context = load_authoritative_context(
                cursor, facts, expense_id=expense_id, routed_target=routed_target
            )
            try:
                resolution = resolve(facts.current_state, command.trigger_id, context)
            except NoRuleApplies:
                if facts.terminal_locked_at is not None:
                    # `03` §11 строка 12: a terminal case is not reopened. Saying
                    # "no rule covers this" would describe the catalogue; what
                    # the caller needs to know is that the case is closed.
                    raise TerminalLocked(
                        f"case {facts.case_id} is terminal; only late evidence"
                        " or a linked case remain (`03` §11)"
                    ) from None
                raise
            rule = resolution.rule

            unresolved = _RULES_NEEDING_UNRESOLVED.get(rule.id)
            if unresolved is not None:
                raise LoaderIncomplete(
                    f"{rule.id} depends on {unresolved}: {UNRESOLVED_CONTEXT_FIELDS[unresolved]}"
                )

            if facts.terminal_locked_at is not None and rule.outcome_kind not in (
                OutcomeKind.TERMINAL_ANNOTATION,
                OutcomeKind.LINKED_CASE_CREATION,
            ):
                raise TerminalLocked(f"case {facts.case_id} is terminal (`17` §7 I4)")

            if routed_target is not None and rule.multi_target:
                computed = rule.target_for(context)
                if computed != routed_target:
                    raise CommandRejected(
                        f"{rule.id}: routing computed {computed}, caller expected {routed_target}"
                    )

            outcomes = evaluate_guards(cursor, rule, facts, context)

            protocol = _PROTOCOLS.get(rule.outcome_kind)
            if protocol is None:
                raise ProtocolMismatch(f"no commit protocol for {rule.outcome_kind}")
            result = protocol(cursor, command, facts, resolution, outcomes, moment)
            _record_receipt(
                cursor,
                command,
                result.case_id,
                "applied",
                f"rule={result.rule_id};case={result.case_id}",
            )
            return result

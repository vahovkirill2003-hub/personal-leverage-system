"""Executive API — the one public way to run a rule of `03` (`17 v0.4` §§3.1–3.8).

`execute_trigger` is that entry point for every outcome kind, including the ones
that create no transition. What it will not do is return success while having
verified less than the rule demands or written less than the rule demands.

**A rule runs only under a contract.** Each executable rule declares, in one
place: the closed schema of its command, the preconditions that must hold, and
the effects that must be written. A rule without a contract is **closed** — the
route refuses and names the task that owns the missing part. Closing a route is
not a gap in this layer; executing one halfway would be.

Why that matters more than coverage: `03` states many conditions in prose rather
than as a `G`-identifier, and a rule whose guard column is empty is not a rule
without conditions. R67 needs an explicit grant of additional time, R78 needs a
registered late response. Treating "no named guard" as "nothing to check" would
turn every such row into an unconditional permission.

**Nothing normative comes from the caller.** No target state, no guards, no rule
id, and no routing result: a multi-target rule computes its own route from
canonical rows, and until that computation exists the rule is closed rather than
steered by an argument. A payload field outside the command schema rejects the
whole input before any row is read.

**What stays private.** `_apply_transition` and the bundle writers take an
already-resolved rule and are not part of any public surface; the `SM-APP-01`
guardrail checks that no module reaches past them (§7.1).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from dataclasses import replace as dataclasses_replace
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
from pls.state_machine.rules import RULE_CATALOG, RULES_BY_ID, OutcomeKind, Rule
from pls.state_machine.triggers import trigger
from pls.time_budget.timers import within_timebox

__all__ = [
    "CaseDismissed",
    "CommandRejected",
    "ExecutionResult",
    "GuardUnavailable",
    "PreconditionFailed",
    "ProtocolMismatch",
    "RuleNotExecutable",
    "TriggerCommand",
    "execute_trigger",
    "expense_authority",
    "load_authoritative_context",
]

#: Fields the machine computes and never accepts, whatever the command
#: (`17 v0.4` §3.1 пп. 1–3). Named rather than merely absent, so a payload
#: carrying one is refused with the reason said out loud.
FORBIDDEN_INPUT_FIELDS = frozenset(
    {"to_state", "target", "target_state", "rule_id", "rule", "guards", "guard_results"}
)


class CommandRejected(TransitionRejected):
    """The input is not admissible; nothing was read and nothing written."""


class RuleNotExecutable(TransitionRejected):
    """The resolved rule has no execution contract here, so the route is closed.

    The rule itself is valid and resolvable — what is missing is the ability to
    verify all of its conditions or to write all of its mandatory records. The
    message names what is missing and who owns it.
    """


class PreconditionFailed(TransitionRejected):
    """A condition `03` states in prose does not hold."""


class ProtocolMismatch(TransitionRejected):
    """The resolved rule's outcome kind has no protocol here (`17 v0.4` §3.2)."""


class CaseDismissed(TransitionRejected):
    """The entry was closed administratively; no changing command is admitted.

    `17 v0.4` §3.4: the canonical mark is a `pre_experiment_dismissal` row with
    this `case_id`, read by the loader **first**. A missing
    `active_experiment_slot` row is not that mark and is not used here — the slot
    is released on terminal statuses too.
    """


class GuardUnavailable(TransitionRejected):
    """A guard the rule demands has no implementation yet; it is not assumed."""


class ContextUnavailable(TransitionRejected):
    """No rule resolved, and a candidate was ruled out by a fact nobody can read yet.

    Without this, such a command is refused as `NoRuleApplies` — true in the
    letter and misleading in substance: it says no row of `03` covers the
    command, when a row does cover it and the fact that would select it has no
    canonical source. The two call for different work, so they are different
    refusals, and this one names the field and the task that owns it.
    """


@dataclass(frozen=True)
class TriggerCommand:
    """The public input of `execute_trigger` (`17 v0.4` §3.1).

    `case_id` and `expected_case_version` are both absent exactly for creation
    (§3.7), where no case row exists and there is no version to expect.
    """

    trigger_id: str
    actor_type: str
    idempotency_key: str
    case_id: UUID | None = None
    expected_case_version: int | None = None
    actor_id: str | None = None
    payload: Mapping[str, object] = ()  # type: ignore[assignment]

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", dict(self.payload))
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


#: The version of the fingerprint algorithm a receipt was written under. It is
#: part of the stored string, not an assumption: a receipt written by an earlier
#: build carries a different algorithm, and a comparison that ignored that would
#: be comparing two different functions.
FINGERPRINT_VERSION = "2"


class FingerprintNotRepresentable(CommandRejected):
    """A payload value the fingerprint cannot represent without losing it.

    Rendering such a value with `str` is exactly the defect this type exists to
    prevent: it would make distinct commands share a fingerprint. The command is
    refused before anything is read.
    """


def _fingerprint_value(value: object) -> object:
    """A representation that keeps the type, not just the text.

    `42` and `"42"` are different commands: the schema accepts one and rejects
    the other, so a fingerprint that renders both as `42` lets the rejected one
    replay the accepted one's outcome. Every value is therefore tagged with its
    type, and a type that has no tag is refused rather than stringified.
    """
    # bool before int: `True` is an `int` in Python, and `1` is not `True` here.
    if value is None:
        return ["none", ""]
    if isinstance(value, bool):
        return ["bool", "true" if value else "false"]
    if isinstance(value, int):
        return ["int", str(value)]
    if isinstance(value, float):
        return ["float", repr(value)]
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, UUID):
        return ["uuid", str(value)]
    if isinstance(value, datetime):
        return ["datetime", value.isoformat()]
    if isinstance(value, Mapping):
        return [
            "map",
            {str(name): _fingerprint_value(item) for name, item in sorted(value.items())},
        ]
    if isinstance(value, (list, tuple)):
        return ["list", [_fingerprint_value(item) for item in value]]
    raise FingerprintNotRepresentable(
        f"the fingerprint has no representation for a payload value of type"
        f" {type(value).__name__}; `str` would make distinct commands identical"
    )


def command_fingerprint(command: TriggerCommand) -> str:
    """A digest of everything that makes this command *this* command.

    An idempotency key promises "you have seen this before". It is a promise
    about the command, not about the caller's counter: the same key sent with a
    different payload is a different command wearing a used label, and returning
    the first one's outcome for it would answer a question nobody asked.

    Only the fields that decide what gets written are included. `actor_id` is
    not: who relayed the command does not change what it does, and a retry from
    another session must still be recognised as the same command.

    The digest is prefixed by the algorithm version, so a stored fingerprint
    says which function produced it instead of being assumed to be this one.
    """
    material = {
        "trigger_id": command.trigger_id,
        "case_id": None if command.case_id is None else str(command.case_id),
        "expected_case_version": command.expected_case_version,
        "actor_type": command.actor_type,
        "payload": {
            name: _fingerprint_value(value) for name, value in sorted(command.payload.items())
        },
    }
    canonical = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{FINGERPRINT_VERSION}:{digest}"


@dataclass(frozen=True)
class ExecutionResult:
    """What a committed execution produced, and what a replay returns verbatim."""

    rule_id: str
    outcome_kind: OutcomeKind
    case_id: UUID
    event_id: UUID
    transition_id: UUID | None
    from_state: str | None
    to_state: str | None
    case_version_before: int
    case_version_after: int
    replayed: bool = False
    fingerprint: str = ""

    def as_receipt(self) -> str:
        """Serialize the outcome for `command_receipt.outcome_ref` (`14` §4).

        The receipt has to carry the real result: a replay that reconstructed
        plausible-looking ids would answer a repeated command with something
        that never happened.
        """
        return json.dumps(
            {
                "fingerprint": self.fingerprint,
                "rule_id": self.rule_id,
                "outcome_kind": self.outcome_kind.value,
                "case_id": str(self.case_id),
                "event_id": str(self.event_id),
                "transition_id": None if self.transition_id is None else str(self.transition_id),
                "from_state": self.from_state,
                "to_state": self.to_state,
                "case_version_before": self.case_version_before,
                "case_version_after": self.case_version_after,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_receipt(cls, stored: str) -> ExecutionResult:
        record = json.loads(stored)
        transition = record["transition_id"]
        return cls(
            fingerprint=record.get("fingerprint", ""),
            rule_id=record["rule_id"],
            outcome_kind=OutcomeKind(record["outcome_kind"]),
            case_id=UUID(record["case_id"]),
            event_id=UUID(record["event_id"]),
            transition_id=None if transition is None else UUID(transition),
            from_state=record["from_state"],
            to_state=record["to_state"],
            case_version_before=record["case_version_before"],
            case_version_after=record["case_version_after"],
            replayed=True,
        )


# --- command schemas (§3.1 п. 4) -------------------------------------------


@dataclass(frozen=True)
class Field:
    """One field of a command schema: its type and whether it is mandatory."""

    type: type | tuple[type, ...]
    required: bool = True


@dataclass(frozen=True)
class CommandSchema:
    """A closed schema. Anything not declared here rejects the whole input.

    Closed rather than permissive on purpose: a payload field nobody declared is
    either a caller trying to steer the machine or a command that has drifted
    from its schema, and neither should be tolerated silently.
    """

    fields: Mapping[str, Field]

    def validate(self, payload: Mapping[str, object], *, rule_id: str) -> None:
        unknown = sorted(set(payload) - set(self.fields))
        if unknown:
            raise CommandRejected(
                f"{rule_id}: fields outside the command schema: {', '.join(unknown)}"
            )
        for name, field in self.fields.items():
            if name not in payload:
                if field.required:
                    raise CommandRejected(f"{rule_id}: mandatory field {name} is absent")
                continue
            if not isinstance(payload[name], field.type):
                expected = getattr(field.type, "__name__", str(field.type))
                raise CommandRejected(f"{rule_id}: field {name} must be {expected}")


#: `03 v2.2` §5, `G27`: the closed list of grounds on which an entry may be
#: dismissed before Experiment Planning. A dismissal names one of these; a
#: free-text reason is a record, not a ground.
DISMISSAL_GROUNDS = (
    "OUT_OF_DOMAIN",
    "NO_CONCRETE_CURRENT_DECISION",
    "CLARIFICATION_CANNOT_MAKE_IT_ADMISSIBLE",
    "RELEVANCE_LOST",
    "USER_STOPPED_PREPARATION",
)

#: The ground that is Кирилл's own decision, and therefore always needs his
#: confirmation (`03 v2.2` §7, §10.1 columns "Требуется подтверждение").
GROUND_REQUIRING_CONFIRMATION = "USER_STOPPED_PREPARATION"

DISMISSAL_SCHEMA = CommandSchema(
    {
        "ground": Field(str),
        "original_request_ref": Field(str),
        "reason": Field(str),
        "actual_system_time_sec": Field((int, float)),
        "user_confirmation_event_id": Field(UUID, required=False),
    }
)

CREATION_SCHEMA = CommandSchema(
    {
        "message_ref": Field(str),
        "materials_ref": Field(str),
        "baseline_ref": Field(str),
        "timezone": Field(str),
        "depth_level": Field(str, required=False),
    }
)

LATE_EVIDENCE_SCHEMA = CommandSchema(
    {
        "provenance": Field(str),
        "source": Field(str),
        "captured_at": Field((str, datetime)),
        "content_hash": Field(str),
        "strength": Field(str),
        "rationale": Field(str),
    }
)


# --- authoritative context loader (§3.3 шаг 4) -----------------------------


def _scalar(cursor: psycopg.Cursor, sql: str, params: tuple[object, ...]) -> object:
    cursor.execute(sql, params)
    row = cursor.fetchone()
    return None if row is None else row[0]


def _exists(cursor: psycopg.Cursor, table: str, case_id: UUID) -> bool:
    return bool(
        _scalar(cursor, f"SELECT EXISTS (SELECT 1 FROM {table} WHERE case_id = %s)", (case_id,))
    )


def _latest_of(cursor: psycopg.Cursor, case_id: UUID, types: tuple[str, ...]) -> str | None:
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


@dataclass(frozen=True)
class ExpenseAuthority:
    """What the canonical rows say about one expense's authorisation.

    `authorised` is deliberately not the whole of `G10_EXPENSE_AUTHORIZED`:
    `03 v2.2` §5 requires the amount, the purpose **and the risk** to have been
    confirmed individually by Кирилл, and the correspondence of shown risks to
    the decision belongs to the authority engine of TB-09. What this answers is
    the negative side, which is decidable here: with no active grant covering
    these terms, the expense is certainly not authorised, because an unmodelled
    dimension can only withhold authority, never add it.
    """

    expense_exists: bool
    authorised_on_modelled_terms: bool
    reason: str


def expense_authority(cursor: psycopg.Cursor, case_id: UUID, expense_id: UUID) -> ExpenseAuthority:
    """Read one expense's authorisation from its own consent and grant.

    Per expense, never per case: `PLS-009` confirms every expense separately, so
    "this case holds some authority somewhere" answers a different question. The
    grant must be active, belong to the same case, rest on the expense's own
    consent, and cover the amount, currency and purpose actually requested.
    """
    cursor.execute(
        """
        SELECT e.request_amount, e.request_currency, e.request_purpose,
               c.revoked_by_consent_id, g.status, g.scope_amount, g.scope_currency,
               g.scope_purpose, g.valid_until, g.case_id, c.case_id
        FROM expense e
        LEFT JOIN consent c ON c.id = e.consent_id
        LEFT JOIN authority_grant g ON g.id = e.authorization_grant_id AND g.consent_id = c.id
        WHERE e.id = %s AND e.case_id = %s
        """,
        (expense_id, case_id),
    )
    row = cursor.fetchone()
    if row is None:
        return ExpenseAuthority(False, False, "no such expense in this case")

    (
        amount,
        currency,
        purpose,
        revoked_by,
        status,
        scope_amount,
        scope_currency,
        scope_purpose,
        valid_until,
        grant_case,
        consent_case,
    ) = row

    if revoked_by is not None:
        return ExpenseAuthority(True, False, "the consent behind this expense was revoked")
    if status is None:
        return ExpenseAuthority(True, False, "no authority grant rests on this expense's consent")
    if status != "active":
        return ExpenseAuthority(True, False, f"the authority grant is {status}, not active")
    if grant_case != case_id or consent_case != case_id:
        return ExpenseAuthority(True, False, "consent or grant belongs to another case")
    if scope_amount is None or amount > scope_amount:
        return ExpenseAuthority(True, False, "the requested amount exceeds the granted scope")
    if scope_currency != currency:
        return ExpenseAuthority(True, False, "the requested currency is outside the granted scope")
    if scope_purpose is not None and scope_purpose != purpose:
        return ExpenseAuthority(True, False, "the requested purpose is outside the granted scope")
    if valid_until is not None:
        expired = _scalar(cursor, "SELECT %s < now()", (valid_until,))
        if expired:
            return ExpenseAuthority(True, False, "the authority grant has expired")
    return ExpenseAuthority(True, True, "an active grant covers these terms")


def load_authoritative_context(
    cursor: psycopg.Cursor,
    facts: CaseFacts,
    *,
    expense_id: UUID | None = None,
) -> ResolutionContext:
    """Read the facts a rule may branch on, from canonical rows only.

    Runs after the row lock, so nothing it reads can change under the command.
    No field is inferred from the current state alone: `REWORK_REQUIRED` and
    `REVALIDATION_REQUIRED` are reachable on both sides of the boundaries that
    matter, so the boundaries are read from the ledger instead.

    `routed_target` is never filled here. A multi-target rule's route is computed
    from canonical records by its own contract, and no argument of this loader
    can influence it.
    """
    case_id = facts.case_id

    if _exists(cursor, "pre_experiment_dismissal", case_id):
        raise CaseDismissed(
            f"case {case_id} was closed administratively; changing commands are refused"
        )

    authority = expense_authority(cursor, case_id, expense_id) if expense_id is not None else None

    return ResolutionContext(
        planning_entered=bool(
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
        or facts.current_state == "EXPERIMENT_PLANNING",
        first_user_acceptance_entered=bool(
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
        or facts.current_state == "USER_ACCEPTANCE",
        experiment_started=_exists(cursor, "experiment_anchor", case_id),
        countable_external_action=_exists(cursor, "external_action", case_id),
        preparation_suspended=(
            _latest_of(cursor, case_id, ("PREPARATION_LIMIT_REACHED", "ADDITIONAL_TIME_APPROVED"))
            == "PREPARATION_LIMIT_REACHED"
        ),
        workload_suspended=(
            _latest_of(
                cursor,
                case_id,
                ("USER_LOAD_LIMIT_REACHED", "USER_ACCEPTED", "RESUMPTION_CONFIRMED"),
            )
            == "USER_LOAD_LIMIT_REACHED"
        ),
        deferred_decision_pending=(
            _latest_of(
                cursor,
                case_id,
                ("DECISION_DEFERRED", "DECISION_RECORDED", "EXTERNAL_WAIT_STARTED"),
            )
            == "DECISION_DEFERRED"
        ),
        expense_involved=expense_id is not None,
        expense_authorized=bool(authority and authority.authorised_on_modelled_terms),
        return_state=None,
        routed_target=None,
    )


#: Context fields no canonical source can answer yet, with the owning task. A
#: rule whose resolution or guards would read one of these has no contract here
#: and is closed: a default in this table would decide a route silently.
UNAVAILABLE_CONTEXT = {
    "counted": "`G18_COUNTED` and the counting rules of `03 v2.2` §17 — TB-08, TB-09",
    "unrecorded_available_data": "the §9.1 evidence predicate — TB-08",
    "user_acceptance_mode": "the acceptance mode of the current `USER_ACCEPTANCE` — TB-08",
    "return_state": "the recorded return state of a pause — TB-10",
}


def _candidates_ruled_out_by_unavailable_context(
    state: str, trigger_id: str
) -> tuple[tuple[str, str], ...]:
    """Rules covering this (state, trigger) whose qualifier reads an absent fact.

    Consulted only after the resolver has already found nothing, so it never
    decides a route — it only explains a refusal that has already happened.
    """
    ruled_out: list[tuple[str, str]] = []
    for rule in RULE_CATALOG:
        if trigger_id not in rule.triggers or state not in rule.source_states:
            continue
        for field in rule.qualifier.reads:
            if field in UNAVAILABLE_CONTEXT:
                ruled_out.append((rule.id, field))
    return tuple(ruled_out)


# --- guards (§3.3 шаг 6) ---------------------------------------------------

GuardVerdict = tuple[bool, str]

#: Guards and preconditions receive the whole command, not only its payload.
#: A guard may have to know *what is being commanded* and not merely what the
#: caller said about it: `G27` admits the ground "relevance lost" on a recorded
#: loss, and the command that records the loss is itself such a record. Handing
#: the payload alone would leave that case undecidable without inventing a
#: payload field for it, which is exactly the caller-proposed discriminator
#: `03 v2.1` §9.1 п. 4 refuses.
GuardImplementation = Callable[
    [psycopg.Cursor, CaseFacts, ResolutionContext, "TriggerCommand"], GuardVerdict
]


def _guard_g27(
    cursor: psycopg.Cursor,
    facts: CaseFacts,
    context: ResolutionContext,
    command: TriggerCommand,
) -> GuardVerdict:
    """`G27_PRE_EXPERIMENT_DISMISSIBLE` as `03 v2.2` §5 defines it.

    Two halves, and the second one is the half a looser reading drops: Planning
    has not begun **and at least one of the five listed grounds holds**. A
    dismissal with no admissible ground fails the guard however clean the case
    looks otherwise.
    """
    if context.planning_entered:
        return False, "Experiment Planning has begun; the entry is no longer dismissible"

    ground = command.payload.get("ground")
    if ground not in DISMISSAL_GROUNDS:
        return False, f"{ground!r} is not one of the grounds `03 v2.2` §5 admits"

    if ground == "RELEVANCE_LOST" and not _relevance_loss_established(
        cursor, facts.case_id, command
    ):
        return False, "the ground is a lost relevance, but no such event is recorded"

    return True, f"ground {ground} holds and Experiment Planning has not begun"


def _relevance_loss_established(
    cursor: psycopg.Cursor, case_id: UUID, command: TriggerCommand
) -> bool:
    """Is the relevance of this case lost, as a fact of the case?

    Two ways, and the second is not a relaxation of the first. A dismissal that
    *cites* an earlier loss must find it in the ledger. A command that **is** the
    `RELEVANCE_LOST` trigger is the record of that loss — `17 v0.4` §1.2 gives
    `RecordRelevanceOutcome` the event and the disposition together — so
    demanding a prior event would demand that the loss be recorded before the
    command that records it, and R63 (`03 v2.2` §9 строка 15) would be
    unreachable by construction.

    What this does not do is let the caller assert the ground: the trigger is a
    registry identifier checked before anything is read, not a payload field.
    """
    if command.trigger_id == "RELEVANCE_LOST":
        return True
    return bool(
        _scalar(
            cursor,
            "SELECT EXISTS (SELECT 1 FROM event WHERE case_id = %s AND type = 'RELEVANCE_LOST')",
            (case_id,),
        )
    )


def _guard_g26(
    cursor: psycopg.Cursor,
    facts: CaseFacts,
    context: ResolutionContext,
    command: TriggerCommand,
) -> GuardVerdict:
    """`G26_LATE_EVIDENCE_ONLY` as `03 v2.2` §5 defines it.

    The third clause — that the record creates no new action, obligation or
    change of terminal status — is a property of the protocol that writes it
    (§3.5 touches neither `case_record` nor any action or authority table), so
    it is guaranteed by construction rather than measured. The first two clauses
    are read here.
    """
    if facts.terminal_locked_at is None:
        return False, "late evidence applies to a terminal case only"
    return True, f"case terminal since {facts.terminal_locked_at.isoformat()}"


def _guard_g20(
    cursor: psycopg.Cursor,
    facts: CaseFacts,
    context: ResolutionContext,
    command: TriggerCommand,
) -> GuardVerdict:
    """`G20_WITHIN_TIMEBOX`: the synchronous day-14 guard, on the DB clock."""
    return within_timebox(cursor, facts.case_id)


def _guard_g28(
    cursor: psycopg.Cursor,
    facts: CaseFacts,
    context: ResolutionContext,
    command: TriggerCommand,
) -> GuardVerdict:
    """`G28_EXPERIMENT_STARTABLE` (`03 v2.3` §5), read from the records.

    «Это первый `USER_ACCEPTED`, который разрешает первый переход данного
    кейса в `EXECUTION`; `experiment_started_at` ранее не установлен.» Both
    clauses are facts of the ledger, not of the command: no anchor row, and no
    `state_transition` into `EXECUTION` ever. The anchor's set-once rule makes a
    second start impossible anyway; the guard refuses it before the bundle is
    computed, so the refusal is a verdict and not a constraint error.
    """
    if _exists(cursor, "experiment_anchor", facts.case_id):
        return False, "experiment_started_at is already set"
    entered = _scalar(
        cursor,
        "SELECT EXISTS (SELECT 1 FROM state_transition"
        " WHERE case_id = %s AND to_state = 'EXECUTION')",
        (facts.case_id,),
    )
    if entered:
        return False, "the case has entered EXECUTION before"
    return True, "no anchor and no earlier transition into EXECUTION"


GUARD_IMPLEMENTATIONS: dict[str, GuardImplementation] = {
    "G20_WITHIN_TIMEBOX": _guard_g20,
    "G26_LATE_EVIDENCE_ONLY": _guard_g26,
    "G27_PRE_EXPERIMENT_DISMISSIBLE": _guard_g27,
    "G28_EXPERIMENT_STARTABLE": _guard_g28,
}

#: Which task owns each guard that is not implemented here. `G10` is still on
#: this list after TB-09: `expense_authority` decides the amount and the purpose
#: from the records, and the negative side with them, but the risk limb of
#: `03 v2.3` §5 has no authoritative record to read — see `CLOSED_RULE_REASONS`
#: for `R30`, which names the missing digest rather than guessing the verdict.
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
    "G10_EXPENSE_AUTHORIZED": "TB-09",
    "G11_PACKAGE_IN_BOUNDS": "TB-09",
    "G12_RESUMPTION_ONLY_ACCEPTED": "TB-08",
    "G13_REPEAT_GATES_COMPLETE": "TB-08",
    "G14_FRESHNESS_CHECKED": "TB-10",
    "G15_EVIDENCE_READY": "TB-08",
    "G16_CLOSURE_COMPLETE": "TB-08",
    "G17_DECISION_UPDATE_COMPLETE": "TB-08",
    "G18_COUNTED": "TB-08",
    "G19_NO_OUTSTANDING_OBLIGATIONS": "TB-09",
    "G21_REVIEW_RESOLVED": "TB-08",
    "G22_STOP_JUSTIFIED": "TB-08",
    "G25_INITIAL_REJECTION_ONLY": "TB-08",
}


def evaluate_guards(
    cursor: psycopg.Cursor,
    rule: Rule,
    facts: CaseFacts,
    context: ResolutionContext,
    command: TriggerCommand,
) -> tuple[GuardOutcome, ...]:
    """Evaluate the guards the resolved rule demands, and only those.

    The requirement resolves into alternative sets (`17 v0.4` §1.3): the command
    passes when every guard of at least one set passes, and the verdicts of that
    set — not of the union — are what gets recorded, so the record says on which
    basis the rule was admitted.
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
            passed, reason = implementation(cursor, facts, context, command)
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


# --- preconditions: the conditions `03` states in prose ---------------------

Precondition = Callable[
    [psycopg.Cursor, CaseFacts, ResolutionContext, "TriggerCommand"], GuardVerdict
]


def _no_action_expense_or_obligation(
    cursor: psycopg.Cursor,
    facts: CaseFacts,
    context: ResolutionContext,
    command: TriggerCommand,
) -> GuardVerdict:
    """`03 v2.2` §7: the dismissal record asserts all three absences.

    Before Experiment Planning an obligation can only have arisen through one of
    the modelled paths — a consent, an authority grant, an external action or an
    expense — so their absence establishes it rather than assuming it. The
    columns of `pre_experiment_dismissal` are `CHECK`-ed to be true, which is
    exactly why they must be verified before the row is written and not after.
    """
    for table, complaint in (
        ("external_action", "an external action was performed"),
        ("expense", "an expense exists"),
        ("authority_grant", "an authority grant exists, so an obligation may stand"),
        ("consent", "a consent exists, so an obligation may stand"),
    ):
        if _exists(cursor, table, facts.case_id):
            return False, complaint
    return True, "no action, expense, grant or consent exists for this case"


#: Why the confirmation-dependent branch of the dismissal is closed. Named in
#: one place because the precondition and the closure of R69 refuse for the same
#: reason, and the reason is a specification gap rather than missing code.
CONFIRMATION_DEPENDENCY = (
    "`03 v2.2` §6 requires the administrative record to carry Кирилл's"
    " confirmation when the closure depends on his choice, and §10.1 requires it"
    " outright once preparation is suspended. In the accepted model a"
    " confirmation is a `consent` created by consuming a `decision_intent`"
    " (`17 v0.5` §4), not a user event of the right shape. Two things are"
    " missing. The mechanism: issuing and CAS-consuming the intent belongs to"
    " TB-09 (`ConsumeDecisionIntent`, §1.2 registry). The subject: the closed"
    " `kind` enum of `decision_intent` (`14 v0.5` §3.5) has no value for an"
    " administrative dismissal of preparation, `pre_experiment_dismissal`"
    " carries `user_confirmation_event_id` and no `consent_id`, and no accepted"
    " section says which event type or which consent constitutes this"
    " confirmation — the same shape of gap `PLS-083` closed for"
    " `kind='linked_case'`. Checking only that an event belongs to this case and"
    " was raised by the user accepts any user event of the case, including"
    " `CASE_SUBMITTED` or `USER_DEFERRED`, as consent to stop the preparation"
)


#: The ground on which `03` makes the confirmement conditional on something this
#: layer cannot read: whether the outcome depends on Кирилл's own decision.
GROUND_OF_UNDETERMINED_DEPENDENCE = "RELEVANCE_LOST"

#: Why a dismissal on a lost relevance refuses rather than running or asking.
RELEVANCE_DEPENDENCE_UNDETERMINED = (
    "`03 v2.2` §9 строка 15 (R63) and строка 6 (R54) both require the"
    " confirmation of Кирилл «если зависит от решения Кирилла», and neither `03`"
    " nor `14 v0.5` nor `17 v0.5` says when a lost relevance depends on his"
    " decision and when it does not. The two cases are real and opposite: an"
    " external deadline that has passed is a fact about the world, while his own"
    " statement that the matter no longer interests him is his decision wearing"
    " the form of a fact. Nothing stored distinguishes them — the record of the"
    " loss carries no provenance of the fact, and `actor_type` names who wrote"
    " the row, not where the fact came from, so a document he uploaded and a"
    " note he typed look alike. Until a criterion is accepted and a"
    " discriminator is stored, a dismissal on this ground is refused: running it"
    " would close an entry on his own say-so with no confirmation at all, and"
    " demanding a confirmation would invent a requirement `03` makes"
    " conditional. The classification is a product decision, not this layer's"
)


def _confirmation_present_when_the_ground_is_kirill(
    cursor: psycopg.Cursor,
    facts: CaseFacts,
    context: ResolutionContext,
    command: TriggerCommand,
) -> GuardVerdict:
    """Кирилл's own decision needs Кирилл's own confirmation — and this cannot
    verify one yet, so it refuses.

    The earlier version of this check read the confirmation event's `case_id`
    and `actor_type` and nothing else. Belonging to the user and to the case
    says **who** acted and **on which case**, never **what he agreed to**: any
    user event of the same case passed. The fix is not a tighter read of the
    same row — the accepted model does not put this confirmation in a row of
    `event` at all, and inventing which event or which consent would stand for
    it is not this layer's to decide. The branch therefore stays closed, with
    the dependency named.

    The branch that does not depend on his choice is untouched and still runs:
    the refusal is the confirmation-dependent one, not the dismissal.
    """
    ground = command.payload.get("ground")
    suspended = context.preparation_suspended

    # A lost relevance is the third branch, and it is the one that cannot even
    # be *classified* here, let alone verified. R63 — the rule of §9 строка 15 —
    # is closed outright, so this guards the other way in: a dismissal under
    # R03/R05/R07 that *cites* an earlier loss as its ground.
    if ground == GROUND_OF_UNDETERMINED_DEPENDENCE:
        raise RuleNotExecutable(
            "a dismissal citing a lost relevance (`03 v2.2` §9 строки 6, 15) cannot be"
            f" classified here. {RELEVANCE_DEPENDENCE_UNDETERMINED}"
        )

    if ground != GROUND_REQUIRING_CONFIRMATION and not suspended:
        return True, "the outcome does not depend on Кирилл's choice"
    raise RuleNotExecutable(
        f"{resolution_ground(ground, suspended)} depends on Кирилл's confirmation,"
        f" and no confirmation can be verified here. {CONFIRMATION_DEPENDENCY}"
    )


def resolution_ground(ground: object, suspended: bool) -> str:
    """Which of the two §7/§10.1 branches is being refused, in its own words."""
    if suspended:
        return "a dismissal of a suspended preparation (`03 v2.2` §10.1)"
    return f"a dismissal on the ground {ground!r} (`03 v2.2` §7)"


def _slot_is_free_for_a_new_case(
    cursor: psycopg.Cursor,
    facts: CaseFacts | None,
    context: ResolutionContext,
    command: TriggerCommand,
) -> GuardVerdict:
    """`03 v2.2` §5 `G01_SCOPE`, the half that is decidable without a case row.

    "No second active experiment" is enforced by the slot's primary key; the
    other half of `G01_SCOPE` — one concrete current decision in the career and
    income domain — is a judgement recorded in the submitted message and belongs
    to the intake command of TB-07.
    """
    taken = _scalar(cursor, "SELECT EXISTS (SELECT 1 FROM active_experiment_slot)", ())
    if taken:
        return False, "another case already holds the active experiment slot"
    return True, "the active experiment slot is free"


# --- rule contracts ---------------------------------------------------------


@dataclass(frozen=True)
class RuleContract:
    """Everything needed to run one rule completely, in one place.

    A rule is executable here only with a contract. The schema closes its input,
    the preconditions carry the conditions `03` states in prose, and the writer
    produces every mandatory record of the row. A contract that could satisfy
    only part of its rule does not exist: the rule is closed instead.

    `prologue` exists for one reason: `command_receipt.case_id` is a foreign key,
    so a command that creates its own case cannot be receipted before that row
    exists. The prologue writes exactly that row and nothing else, keeping the
    receipt as early as the schema allows — before every effect that another
    command could collide with.
    """

    schema: CommandSchema
    preconditions: tuple[tuple[str, Precondition], ...]
    writer: Callable[..., ExecutionResult]
    subject: str = ""
    prologue: Callable[..., None] | None = None


#: Rules that have no contract, with what is missing and who owns it. Built for
#: every rule of the catalogue that is not in `RULE_CONTRACTS`, so a rule can
#: never be silently half-executed by falling through a dispatch table.
CLOSED_RULE_REASONS: dict[str, str] = {
    "R30": (
        "`03 v2.3` §8 строка 3 demands `G10_EXPENSE_AUTHORIZED`, whose positive"
        " verdict `03 v2.3` §5 defines as the amount, the purpose **and the risk**"
        " confirmed individually. TB-09 now carries the first two authoritatively:"
        " an expense is bound to its grant, the grant's money scope is the money"
        " its consent's own intent asked about, and `expense.consent_id` is UNIQUE,"
        " so `expense_authority` decides those terms from the records. The risk"
        " limb has no authoritative record. The only trace of the risk shown is"
        " `decision_intent.shown_risks_ref`, a bare reference with no companion"
        " digest, and `14 v0.5` §3.5.1 settles what that is worth: «Хеш над"
        " неизменившейся строкой ссылки не защищает документ, подменённый по этой"
        " ссылке» — which is why the subject of `PLS-083` takes every reference as"
        " a pair «ссылка + `sha256`». Reading the bare reference as proof that a"
        " particular risk was confirmed would substitute an available attribute for"
        " the subject of the confirmation. Closed pending a decision on a"
        " `shown_risks_sha256` companion column"
    ),
    "R74": (
        "`03 v2.2` §10.2 строка 4 requires the expense and the linked action to be"
        " blocked and cancelled, and the schema has no representation for it:"
        " `expense` and `external_action` are append-only with no status column"
        " (`14 v0.4` §3). Recording three of the four mandatory records would be"
        " a partial execution reported as a success. Blocked pending a schema"
        " decision; the authorisation side is already decidable"
        " (`expense_authority`)"
    ),
    "R53": (
        "`03 v2.3` §9 строка 5 (`PLS-085`) развела этот вход и перенесла в него"
        " требования обеих прежних строк, но исполнимым правило от этого не стало."
        " Отсутствует весь контракт: оба guard-условия — «freshness check выявил"
        " изменение» и «изменение входит в раздел 15» — названы в `03` прозой и"
        " `G`-идентификатора не имеют, поэтому должны стать проверками контракта по"
        " авторитетным записям; из четырёх обязательных записей канонического"
        " источника нет ни у одной, кроме самого изменения: аннулированные гейты —"
        " записи Gate Engine (TB-08), аннулированные подтверждения — записи"
        " Consent/Authority Engine (TB-09), затронутые действия — реестр внешних"
        " действий доменных команд (TB-07); требование подтверждения новой версии"
        " относится к последующей ревалидации и собственного механизма здесь не"
        " имеет. Решение Кирилла от 8 октября 2026: «R53 не обязан ждать реализации"
        " второго маршрута, но его открытие будет отдельным шагом после реализации и"
        " проверки полного контракта». До этого шага маршрут закрыт"
    ),
    "R55": (
        "`03 v2.3` §9 строка 7 (`PLS-085`) привела правило к multi-target, поэтому"
        " целевое состояние обязано вычисляться по каноническим записям: предикат"
        " «есть незарегистрированные доступные данные» (`03 v2.3` §9.1, `PLS-068`)"
        " читает выполненные внешние действия и полученные внешние ответы без"
        " зарегистрированного свидетельства и без раскрытого пробела. Авторитетных"
        " фактов для него нет — они принадлежат TB-08, — а подтверждение «если"
        " зависит от решения Кирилла» упирается в тот же неопределённый критерий"
        " потери актуальности, что и ветка `RELEVANCE_LOST` административного"
        " прекращения. Решение Кирилла от 8 октября 2026: «R55/R64 остаются"
        " закрытыми до реализации авторитетного предиката и проверки требуемого"
        " подтверждения»"
    ),
    "R64": (
        "То же, что у R55, и по тому же решению Кирилла от 8 октября 2026: предикат"
        " §9.1 требует авторитетных фактов TB-08, а требуемое подтверждение —"
        " критерия зависимости исхода от решения Кирилла. `PLS-085` исключил"
        " `PAUSED_USER` из описанного множества настоящей строки, поэтому с R55 она"
        " больше не пересекается, но исполнимой от этого не стала"
    ),
    "R63": (
        "`03 v2.2` §9 строка 15 is the row for a relevance lost before Planning,"
        " and it requires the confirmation of Кирилл «если зависит от решения"
        " Кирилла». Whether it does cannot be decided here, so the rule is"
        " closed **as a rule** rather than per payload: the ground is a field of"
        " the command, and refusing by that field alone let a command name"
        " another ground and keep the route of this one — the trigger is"
        " `RELEVANCE_LOST`, so the event written would still record a relevance"
        " loss. An ordinary dismissal on an objective ground has its own rules"
        " and its own trigger (R03, R05, R07 on `PRE_EXPERIMENT_DISMISSED`) and"
        " is unaffected. "
    )
    + RELEVANCE_DEPENDENCE_UNDETERMINED,
    "R69": (
        "`03 v2.2` §10.1 строка 6 qualifies the row as a dismissal of a"
        " *suspended* preparation, where the confirmation of Кирилл is required"
        " outright — every execution of this rule is the confirmation-dependent"
        " branch, so the rule is closed rather than half-run. "
    )
    + CONFIRMATION_DEPENDENCY,
    "R54": (
        "`03 v2.2` §9 строка 6 qualifies the row as a return to `INTAKE`,"
        " `CLARIFICATION` or `FACT_UNKNOWN_MAPPING` before Planning, so the rule"
        " cannot be resolved without the recorded return state of the pause."
        " That fact has no canonical source yet — it is TB-10's `PAUSED_USER`"
        " record — and the commit itself is the same non-transition commit R63"
        " already runs"
    ),
    "R78": (
        "`03 v2.2` §16.1 строка 2 requires the launch of the new case to be"
        " confirmed by Кирилл, and in the accepted model a confirmation is a"
        " `consent` created by consuming a `decision_intent` — `17 v0.4` §4,"
        " `14 v0.4` §3.5 — not a user event of the right shape. The subject of that"
        " consent is no longer open: `PLS-083` defines it — the twelve fields of"
        " `subject_refs`, the `subject_hash` column and its canonicalisation"
        " (`14 v0.5` §3.5.1), the eight-field command schema and the seven"
        " pre-write checks (`17 v0.5` §3.6). What is missing is the"
        " implementation and its verification: the migration that adds"
        " `subject_hash`, `linked_case.consent_id` and `linked_case"
        ".late_evidence_id`, and the mechanism that issues and CAS-consumes the"
        " intent — both TB-09 by `PLS-083`, with R78 itself TB-07, in that"
        " order. Until they exist nothing here can verify a consent, and"
        " checking only that an event belongs to the case and was raised by the"
        " user accepts a consent given to another decision."
        " The command must also name the particular `late_evidence` row it acts"
        " on and keep that reference in its outcome: the row's mere existence"
        " is not the response this launch is justified by"
    ),
}


def _close_remaining_rules() -> dict[str, str]:
    closed = dict(CLOSED_RULE_REASONS)
    for rule in RULES_BY_ID.values():
        if rule.withdrawn or rule.id in closed or rule.id in _CONTRACTED_RULE_IDS:
            continue
        guards = sorted(rule.guard_ids - set(GUARD_IMPLEMENTATIONS))
        if guards:
            owners = ", ".join(f"{g} ({GUARD_OWNERS.get(g, 'engine task')})" for g in guards)
            closed[rule.id] = f"guards not implemented here: {owners}"
        elif rule.multi_target:
            closed[rule.id] = (
                "the route must be computed from canonical records; no computation exists yet"
            )
        else:
            closed[rule.id] = (
                "the conditions and mandatory records of this row have no contract yet"
            )
    return closed


# --- bundle writers (private; §§3.3–3.7) ------------------------------------


def _now(cursor: psycopg.Cursor) -> datetime:
    cursor.execute("SELECT now()")
    return cursor.fetchone()[0]  # type: ignore[index]


def _write_dismissal(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts,
    resolution: Resolution,
    outcomes: tuple[GuardOutcome, ...],
    moment: datetime,
    ids: dict[str, UUID],
) -> ExecutionResult:
    """§3.4 — non-transition commit for `ADMINISTRATIVE_DISPOSITION`.

    No `state_transition`; `case.state`, `case.status` and `case.version` are all
    left alone. The applied rule is written from the resolution, never from the
    payload: the caller does not get to say which rule was applied to it.
    """
    payload = command.payload
    append_event(
        cursor,
        EventRecord(
            id=ids["event"],
            # The event is the one being recorded, not the disposition it leads
            # to. For R03, R05, R07 and R69 the trigger *is*
            # `PRE_EXPERIMENT_DISMISSED`; for R63 it is `RELEVANCE_LOST`, and
            # `17 v0.4` §1.2 writes that event together with the disposition.
            # Stamping the disposition on both would lose the relevance loss —
            # the very fact `G27` reads back — and report an event that did not
            # happen. The disposition is carried by the `pre_experiment_dismissal`
            # row below, which is the canonical mark (§3.4).
            type=command.trigger_id,
            actor_type=command.actor_type,
            case_id=facts.case_id,
            actor_id=command.actor_id,
            occurred_at=moment,
            causation_id=payload.get("user_confirmation_event_id"),  # type: ignore[arg-type]
            payload_ref=(
                f"rule={resolution.rule.id};ground={payload['ground']};"
                f"request={payload['original_request_ref']}"
            ),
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
            resolution.rule.id,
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
        event_id=ids["event"],
        transition_id=None,
        from_state=facts.current_state,
        to_state=None,
        case_version_before=facts.case_version,
        case_version_after=facts.case_version,
    )


def _write_late_evidence(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts,
    resolution: Resolution,
    outcomes: tuple[GuardOutcome, ...],
    moment: datetime,
    ids: dict[str, UUID],
) -> ExecutionResult:
    """§3.5 — late-evidence commit for `TERMINAL_ANNOTATION` (invariant I6).

    The row lock serialises and nothing is written to `case_record`. The version
    is checked and deliberately not incremented: that is a property of the rule,
    not a missing concurrency check. Writing no action, obligation or status here
    is what makes the third clause of `G26` true by construction.
    """
    payload = command.payload
    append_event(
        cursor,
        EventRecord(
            id=ids["event"],
            type="LATE_EXTERNAL_RESPONSE_RECEIVED",
            actor_type=command.actor_type,
            case_id=facts.case_id,
            actor_id=command.actor_id,
            occurred_at=moment,
            payload_ref=f"rule={resolution.rule.id};source={payload['source']}",
        ),
    )
    evidence_id = ids["evidence"]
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
        "INSERT INTO late_evidence (id, terminal_case_id, evidence_id, received_at) "
        "VALUES (%s, %s, %s, %s)",
        (uuid7(), facts.case_id, evidence_id, moment),
    )
    return ExecutionResult(
        rule_id=resolution.rule.id,
        outcome_kind=resolution.rule.outcome_kind,
        case_id=facts.case_id,
        event_id=ids["event"],
        transition_id=None,
        from_state=facts.current_state,
        to_state=None,
        case_version_before=facts.case_version,
        case_version_after=facts.case_version,
    )


def _create_case_row(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    moment: datetime,
    ids: dict[str, UUID],
) -> None:
    """The `case_record` row alone, so the receipt has something to point at.

    Nothing else is written here. The slot, the event and the genesis transition
    stay in the writer, behind the receipt, so a concurrent duplicate meets the
    command key first rather than the slot's primary key.
    """
    payload = command.payload
    cursor.execute(
        """
        INSERT INTO case_record
          (id, created_at, current_state, current_status, case_version, depth_level, timezone)
        VALUES (%s, %s, 'INTAKE', NULL, 1, %s, %s)
        """,
        (ids["case"], moment, payload.get("depth_level", "std"), payload["timezone"]),
    )


def _write_creation(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts | None,
    resolution: Resolution,
    outcomes: tuple[GuardOutcome, ...],
    moment: datetime,
    ids: dict[str, UUID],
) -> ExecutionResult:
    """§3.7 — creation protocol for R01.

    There is no case row to lock, so serialisation comes from unique constraints:
    the receipt under `UNIQUE(command_type, idempotency_key)`, written before
    this, and the slot under `UNIQUE(user_scope)`.
    """
    payload = command.payload
    case_id = ids["case"]
    cursor.execute(
        "INSERT INTO active_experiment_slot (user_scope, case_id) VALUES ('single-user', %s)",
        (case_id,),
    )
    append_event(
        cursor,
        EventRecord(
            id=ids["event"],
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
    append_state_transition(
        cursor,
        StateTransitionRecord(
            id=ids["transition"],
            case_id=case_id,
            event_id=ids["event"],
            from_state=None,
            to_state="INTAKE",
            guard_results_ref=serialize_guard_results(outcomes),
            case_version_before=0,
            case_version_after=1,
        ),
    )
    return ExecutionResult(
        rule_id=resolution.rule.id,
        outcome_kind=resolution.rule.outcome_kind,
        case_id=case_id,
        event_id=ids["event"],
        transition_id=ids["transition"],
        from_state=None,
        to_state="INTAKE",
        case_version_before=0,
        case_version_after=1,
    )


def _apply_transition(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts,
    resolution: Resolution,
    outcomes: tuple[GuardOutcome, ...],
    moment: datetime,
    ids: dict[str, UUID],
) -> ExecutionResult:
    """§3.3 — transition protocol. Private, and it takes a resolved rule only."""
    rule = resolution.rule
    to_state = (
        resolution.target
        if rule.outcome_kind is OutcomeKind.STATE_TRANSITION
        else facts.current_state
    )
    assert to_state is not None

    append_event(
        cursor,
        EventRecord(
            id=ids["event"],
            type=trigger(command.trigger_id).product_event or f"RULE_APPLIED_{rule.id}",
            actor_type=command.actor_type,
            case_id=facts.case_id,
            actor_id=command.actor_id,
            occurred_at=moment,
            payload_ref=f"rule={rule.id};trigger={command.trigger_id}",
        ),
    )
    version_after = facts.case_version + 1
    append_state_transition(
        cursor,
        StateTransitionRecord(
            id=ids["transition"],
            case_id=facts.case_id,
            event_id=ids["event"],
            from_state=facts.current_state,
            to_state=to_state,
            guard_results_ref=serialize_guard_results(outcomes),
            case_version_before=facts.case_version,
            case_version_after=version_after,
        ),
    )
    terminal = to_state in TERMINAL_STATES
    cursor.execute(
        """
        UPDATE case_record
        SET current_state = %s, current_status = %s, case_version = %s,
            terminal_locked_at = CASE WHEN %s THEN now() ELSE terminal_locked_at END
        WHERE id = %s
        """,
        (
            to_state,
            to_state if to_state in STATUS_STATES else None,
            version_after,
            terminal,
            facts.case_id,
        ),
    )
    if terminal:
        cursor.execute("DELETE FROM active_experiment_slot WHERE case_id = %s", (facts.case_id,))
    return ExecutionResult(
        rule_id=rule.id,
        outcome_kind=rule.outcome_kind,
        case_id=facts.case_id,
        event_id=ids["event"],
        transition_id=ids["transition"],
        from_state=facts.current_state,
        to_state=to_state,
        case_version_before=facts.case_version,
        case_version_after=version_after,
    )


_DISMISSAL_CONTRACT = RuleContract(
    schema=DISMISSAL_SCHEMA,
    preconditions=(
        ("no_action_expense_or_obligation", _no_action_expense_or_obligation),
        (
            "confirmation_when_the_choice_is_kirill",
            _confirmation_present_when_the_ground_is_kirill,
        ),
    ),
    writer=_write_dismissal,
    subject="административное прекращение обработки входа",
)

RULE_CONTRACTS: dict[str, RuleContract] = {
    "R01": RuleContract(
        schema=CREATION_SCHEMA,
        preconditions=(("slot_is_free", _slot_is_free_for_a_new_case),),
        writer=_write_creation,
        subject="создание кейса",
        prologue=_create_case_row,
    ),
    "R03": _DISMISSAL_CONTRACT,
    "R05": _DISMISSAL_CONTRACT,
    "R07": _DISMISSAL_CONTRACT,
    "R77": RuleContract(
        schema=LATE_EVIDENCE_SCHEMA,
        preconditions=(),
        writer=_write_late_evidence,
        subject="регистрация позднего свидетельства",
    ),
}

_CONTRACTED_RULE_IDS = frozenset(RULE_CONTRACTS)
CLOSED_RULES = _close_remaining_rules()


# --- idempotency (§3.7, `14` §4) -------------------------------------------


def _replay(cursor: psycopg.Cursor, command: TriggerCommand) -> ExecutionResult | None:
    """The stored outcome of this exact command, or a refusal, or nothing.

    Three answers, and the middle one is the point: a key that was used for a
    different command is not a repeat, and is refused rather than answered with
    somebody else's result.

    The refusal costs exactly one read — the receipt itself, which is what the
    fingerprint is compared against. Nothing of the case is read: no lock is
    taken for a creation, no authoritative context is loaded, no rule is
    resolved, and nothing at all is written. Saying "before anything is read"
    would be wrong, and the distinction matters: this reads the record of
    commands, never the state of a case.
    """
    stored = _scalar(
        cursor,
        "SELECT outcome_ref FROM command_receipt WHERE command_type = %s AND idempotency_key = %s",
        (command.trigger_id, command.idempotency_key),
    )
    if stored is None:
        return None

    result = ExecutionResult.from_receipt(str(stored))

    # The same typed contract the first execution was held to, applied to the
    # repeat before its outcome is returned (the check PR #18 added). The
    # fingerprint alone decides identity, and that is enough once it keeps types;
    # this is the second layer, and it is the one that does not depend on the
    # digest being right. It is validated against the schema of the rule the
    # receipt names, because that is the rule whose outcome is about to be
    # returned — not the rule this command would resolve to now.
    contract = RULE_CONTRACTS.get(result.rule_id)
    if contract is None:
        raise RuleNotExecutable(
            f"the receipt for {command.idempotency_key!r} names {result.rule_id}, whose route is"
            " closed in this build, so its outcome has no contract to be checked against: "
            + CLOSED_RULES.get(result.rule_id, "no contract declared")
        )
    contract.schema.validate(command.payload, rule_id=result.rule_id)

    expected = command_fingerprint(command)
    stored_version = result.fingerprint.split(":", 1)[0] if ":" in result.fingerprint else ""

    # Compatibility with receipts already stored, stated rather than assumed.
    # A receipt written before the typed fingerprint carries either no
    # fingerprint at all or an untagged digest of the old, type-blind function.
    # Comparing this command's digest against it would compare two different
    # functions, and answering the repeat without comparing anything is exactly
    # the hole the version tag closes. Both cases are refused, with the cause
    # named: nothing is written either way, so the refusal costs the caller the
    # replay and never a second effect.
    if stored_version != FINGERPRINT_VERSION:
        carries = (
            "no fingerprint at all"
            if not result.fingerprint
            else f"an untagged digest ({result.fingerprint[:8]}…)"
            if not stored_version
            else f"fingerprint version {stored_version}"
        )
        raise CommandRejected(
            f"idempotency key {command.idempotency_key!r} has a receipt carrying {carries},"
            f" and this build computes fingerprint version {FINGERPRINT_VERSION}: the two are"
            " different functions, so the stored outcome is not replayed and nothing is"
            " written. The command may already have been executed — read the stored"
            " outcome of this key in `command_receipt.outcome_ref` and establish what it"
            " did before doing anything further. Reissuing the same command under another"
            " idempotency key would execute it a second time, so it is not the remedy:"
            " the deduplication is the protection being refused, not the obstacle"
        )

    if result.fingerprint != expected:
        raise CommandRejected(
            f"idempotency key {command.idempotency_key!r} was used for a different command"
            f" (stored {result.fingerprint[:14]}…, this one {expected[:14]}…)"
        )
    return result


def _record_receipt(
    cursor: psycopg.Cursor, command: TriggerCommand, result: ExecutionResult
) -> None:
    """Write the receipt **before** the effects, carrying the real outcome.

    Two things follow from writing it first. A concurrent duplicate blocks on the
    unique key instead of racing ahead into the effects, and what a replay
    returns is the outcome that actually happened — which is possible only
    because the ids of the bundle are drawn before anything is written, not
    discovered afterwards.
    """
    cursor.execute(
        """
        INSERT INTO command_receipt
          (id, command_type, idempotency_key, case_id, actor_type, outcome_ref, outcome_kind)
        VALUES (%s, %s, %s, %s, %s, %s, 'applied')
        """,
        (
            uuid7(),
            command.trigger_id,
            command.idempotency_key,
            result.case_id,
            command.actor_type,
            result.as_receipt(),
        ),
    )


def _bundle_ids() -> dict[str, UUID]:
    return {name: uuid7() for name in ("case", "event", "transition", "evidence")}


def replace_fingerprint(result: ExecutionResult, command: TriggerCommand) -> ExecutionResult:
    """Stamp the command's fingerprint onto the outcome the receipt will carry."""
    return dataclasses_replace(result, fingerprint=command_fingerprint(command))


def _expected_result(
    rule: Rule,
    resolution: Resolution,
    facts: CaseFacts | None,
    ids: dict[str, UUID],
) -> ExecutionResult:
    """The outcome the effects are about to produce, computed before writing it.

    This is what makes a receipt-first order possible at all: every identifier
    of the bundle is drawn up front, and the shape of the outcome follows from
    the rule's kind, so the receipt can carry the true result rather than a
    promise to fill it in later. The writer's own result is compared against
    this afterwards, so the two can never drift apart silently.
    """
    if facts is None:  # creation (§3.7): the case row does not exist yet
        return ExecutionResult(
            rule_id=rule.id,
            outcome_kind=rule.outcome_kind,
            case_id=ids["case"],
            event_id=ids["event"],
            transition_id=ids["transition"],
            from_state=None,
            to_state="INTAKE",
            case_version_before=0,
            case_version_after=1,
        )

    if rule.outcome_kind in (OutcomeKind.STATE_TRANSITION, OutcomeKind.SELF_TRANSITION):
        to_state = (
            resolution.target
            if rule.outcome_kind is OutcomeKind.STATE_TRANSITION
            else facts.current_state
        )
        assert to_state is not None
        return ExecutionResult(
            rule_id=rule.id,
            outcome_kind=rule.outcome_kind,
            case_id=facts.case_id,
            event_id=ids["event"],
            transition_id=ids["transition"],
            from_state=facts.current_state,
            to_state=to_state,
            case_version_before=facts.case_version,
            case_version_after=facts.case_version + 1,
        )

    # The kinds that write no transition and do not advance the projection.
    return ExecutionResult(
        rule_id=rule.id,
        outcome_kind=rule.outcome_kind,
        case_id=facts.case_id,
        event_id=ids["event"],
        transition_id=None,
        from_state=facts.current_state,
        to_state=None,
        case_version_before=facts.case_version,
        case_version_after=facts.case_version,
    )


def execute_trigger(
    connection: psycopg.Connection,
    command: TriggerCommand,
    *,
    expense_id: UUID | None = None,
) -> ExecutionResult:
    """Run one rule of `03` — the only public way to do so (`17 v0.4` §3.1).

    `expense_id` names the expense a rule is about when the rule is about one; it
    selects a subject, never a route or a verdict, and the loader reads that
    expense's own authorisation.

    The whole execution is one transaction, and a refusal at any step aborts it,
    so a partial effect cannot be observed. A repeat of the same command returns
    the stored outcome of the first one.
    """
    trigger(command.trigger_id)  # closed type, before any state is read

    try:
        with connection.transaction():
            with connection.cursor() as cursor:
                return _execute(cursor, command, expense_id)
    except psycopg.errors.UniqueViolation as clash:
        if clash.diag.constraint_name != "uq_command_receipt_key":
            raise
        # A concurrent duplicate got there first. It has committed by the time
        # this transaction fails, so its outcome is readable now.
        with connection.transaction():
            with connection.cursor() as cursor:
                replayed = _replay(cursor, command)
        if replayed is None:  # pragma: no cover - the row is committed by then
            raise
        return replayed


def _execute(
    cursor: psycopg.Cursor, command: TriggerCommand, expense_id: UUID | None
) -> ExecutionResult:
    ids = _bundle_ids()

    if command.case_id is None:
        replayed = _replay(cursor, command)
        if replayed is not None:
            return replayed
        return _run(cursor, command, None, ResolutionContext(), ids)

    facts = load_case_facts(cursor, command.case_id)

    # Read the receipt **inside** the lock: a duplicate that queued behind the
    # first one must see its result, not a version conflict against the version
    # the first one has just advanced.
    replayed = _replay(cursor, command)
    if replayed is not None:
        return replayed

    if facts.case_version != command.expected_case_version:
        raise VersionConflict(command.expected_case_version or 0, facts)

    context = load_authoritative_context(cursor, facts, expense_id=expense_id)
    try:
        resolution = resolve(facts.current_state, command.trigger_id, context)
    except NoRuleApplies:
        if facts.terminal_locked_at is not None:
            raise TerminalLocked(
                f"case {facts.case_id} is terminal; only late evidence or a linked case"
                " remain (`03 v2.2` §11)"
            ) from None
        missing = _candidates_ruled_out_by_unavailable_context(
            facts.current_state, command.trigger_id
        )
        if missing:
            raise ContextUnavailable(
                f"{', '.join(rule_id for rule_id, _ in missing)} cover"
                f" {command.trigger_id} in {facts.current_state}, but selecting one needs "
                + "; ".join(f"{field} ({UNAVAILABLE_CONTEXT[field]})" for _, field in missing)
            ) from None
        raise

    rule = resolution.rule

    # `17 v0.4` §5: a hold blocks every case-changing command except the closed
    # list of exceptions. `RegisterLateEvidence` on a terminal case is on that
    # list; the timer materialisation and the recovery commands do not run
    # through this entry point at all.
    if facts.diagnostic_hold and rule.outcome_kind is not OutcomeKind.TERMINAL_ANNOTATION:
        raise DiagnosticHoldActive(
            f"case {facts.case_id} is under diagnostic hold; `17 v0.4` §5 admits only"
            " late evidence, the recovery commands and read-only diagnostics"
        )

    if facts.terminal_locked_at is not None and rule.outcome_kind not in (
        OutcomeKind.TERMINAL_ANNOTATION,
        OutcomeKind.LINKED_CASE_CREATION,
    ):
        raise TerminalLocked(f"case {facts.case_id} is terminal (`17 v0.4` §7 I4)")

    return _run(cursor, command, facts, context, ids, resolution=resolution)


def _run(
    cursor: psycopg.Cursor,
    command: TriggerCommand,
    facts: CaseFacts | None,
    context: ResolutionContext,
    ids: dict[str, UUID],
    *,
    resolution: Resolution | None = None,
) -> ExecutionResult:
    """Resolve if needed, verify everything, then write everything."""
    if resolution is None:
        resolution = resolve(None, command.trigger_id, context)
    rule = resolution.rule

    contract = RULE_CONTRACTS.get(rule.id)
    if contract is None:
        raise RuleNotExecutable(
            f"{rule.id} has no execution contract: "
            + CLOSED_RULES.get(rule.id, "no contract declared")
        )

    contract.schema.validate(command.payload, rule_id=rule.id)

    if facts is None:
        moment = _now(cursor)
        seed = CaseFacts(
            case_id=ids["case"],
            current_state="INTAKE",
            current_status=None,
            case_version=0,
            current_revision_id=None,
            depth_level=str(command.payload.get("depth_level", "std")),
            timezone=str(command.payload["timezone"]),
            terminal_locked_at=None,
            diagnostic_hold=False,
            reason_event_id=None,
        )
        outcomes = evaluate_guards(cursor, rule, seed, context, command)
        _verify_preconditions(cursor, contract, seed, context, command, rule)
    else:
        moment = _now(cursor)
        outcomes = evaluate_guards(cursor, rule, facts, context, command)
        _verify_preconditions(cursor, contract, facts, context, command, rule)

    # Everything is verified; from here the command will either write all of its
    # effects or none. The receipt goes first so that a concurrent duplicate
    # blocks on the command key instead of racing ahead into the effects and
    # failing on whatever unique constraint it meets there.
    expected = replace_fingerprint(_expected_result(rule, resolution, facts, ids), command)
    if contract.prologue is not None:
        contract.prologue(cursor, command, moment, ids)
    _record_receipt(cursor, command, expected)

    # The writers build their result from the rule and the ids; the fingerprint
    # belongs to the command, so it is stamped here and the two are compared
    # whole — including it, so a receipt can never describe another command.
    result = replace_fingerprint(
        contract.writer(cursor, command, facts, resolution, outcomes, moment, ids), command
    )
    if result != expected:
        # The receipt has already promised `expected`. A writer that produced
        # something else would leave a receipt describing effects that do not
        # exist, which is exactly what a replay must never return.
        raise ProtocolMismatch(
            f"{rule.id}: the effects differ from the receipted outcome ({result} != {expected})"
        )
    return result


def _verify_preconditions(
    cursor: psycopg.Cursor,
    contract: RuleContract,
    facts: CaseFacts,
    context: ResolutionContext,
    command: TriggerCommand,
    rule: Rule,
) -> None:
    for name, precondition in contract.preconditions:
        passed, reason = precondition(cursor, facts, context, command)
        if not passed:
            raise PreconditionFailed(f"{rule.id}: {name} does not hold — {reason}")

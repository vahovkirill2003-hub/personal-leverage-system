"""Authoritative context of a case and the named predicates that read it.

`03 v2.1` §9.1 п. 4 refuses a target proposed by the caller. A discriminator
proposed by the caller would be the same defect under another name, so
everything a rule may branch on lives here and is read from committed records:
the ledger, `case_record`, the gate and acceptance history.

The `USER_ACCEPTANCE` mode lives here too, and only here. It is a fact of the
case like any other, and carrying it a second time as a call argument would give
the resolver two sources for one truth — the caller's and the case's — with no
rule saying which wins.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

#: `USER_ACCEPTANCE` carries a mode (`03 v2.1` §2); no other state does.
USER_ACCEPTANCE_MODES = frozenset({"INITIAL", "REVALIDATED", "RESUMPTION_ONLY"})

#: The three states before Experiment Planning, where an entry may still be
#: closed administratively (`03 v2.1` §7, §9, §10.1; `PLS-063`).
PRE_PLANNING_STATES = frozenset({"INTAKE", "CLARIFICATION", "FACT_UNKNOWN_MAPPING"})


@dataclass(frozen=True)
class ResolutionContext:
    """Facts read from the case, never taken from the command.

    Defaults describe a case that has just been created: no Planning, no
    acceptance, no start, no action. A resolver call that forgets a field
    therefore fails towards the earliest stage rather than opening a later-stage
    route.

    `first_user_acceptance_entered` is what separates preparation from the rest
    of the case (`03 v2.1` §10.1). It cannot be inferred from the current state:
    `REWORK_REQUIRED` and `REVALIDATION_REQUIRED` are reachable both before the
    first User Acceptance and long after it, so the fact comes from the ledger.

    `expense_involved` describes the action being recorded, read from its own
    record — `03 v2.1` §7 makes `G10_EXPENSE_AUTHORIZED` required "при расходе"
    and not otherwise.

    `expense_authorized` is the verdict of `G10_EXPENSE_AUTHORIZED` on the
    expense in question, read from the authority records. `03 v2.1` §10.2 строка
    4 applies **only** when that verdict is negative, so the fact has to be
    available to the resolver: a trigger named `UNAPPROVED_EXPENSE_DETECTED`
    asserts the absence of authorisation, it does not establish it. The default
    is `False` — an expense is unauthorised until an authority record says
    otherwise, which is also the direction that fails safe.
    """

    planning_entered: bool = False
    first_user_acceptance_entered: bool = False
    experiment_started: bool = False
    countable_external_action: bool = False
    preparation_suspended: bool = False
    workload_suspended: bool = False
    deferred_decision_pending: bool = False
    counted: bool = False
    unrecorded_available_data: bool = False
    expense_involved: bool = False
    expense_authorized: bool = False
    user_acceptance_mode: str | None = None
    return_state: str | None = None
    routed_target: str | None = None

    def __post_init__(self) -> None:
        if (
            self.user_acceptance_mode is not None
            and self.user_acceptance_mode not in USER_ACCEPTANCE_MODES
        ):
            raise ValueError(f"unknown user acceptance mode: {self.user_acceptance_mode}")


@dataclass(frozen=True)
class Qualifier:
    """A named predicate over authoritative context, quoting its `03` phrase.

    Rules whose `03` row is qualified in prose ("до первого действия",
    "приостановленное подготовительное состояние") carry that qualification here
    instead of losing it in a comment. The name is written into the transition's
    guard record, so the reason a rule applied stays readable afterwards.
    """

    name: str
    phrase: str
    predicate: Callable[[ResolutionContext], bool]
    #: Context fields the predicate reads. Declared, not inferred, and only
    #: where it matters: a field no canonical source can answer yet has a
    #: default in `ResolutionContext`, and a predicate reading that default
    #: would decide the qualification silently — "no recorded return state"
    #: would read as "not a return before Planning". The executive uses this to
    #: refuse by name instead (`UNAVAILABLE_CONTEXT`).
    reads: tuple[str, ...] = ()

    def __call__(self, context: ResolutionContext) -> bool:
        return self.predicate(context)


ALWAYS = Qualifier("ALWAYS", "", lambda _: True)
BEFORE_PLANNING = Qualifier("BEFORE_PLANNING", "до Planning", lambda c: not c.planning_entered)
AFTER_PLANNING = Qualifier(
    "AFTER_PLANNING", "после входа в `EXPERIMENT_PLANNING`", lambda c: c.planning_entered
)
BEFORE_FIRST_ACTION = Qualifier(
    "BEFORE_FIRST_ACTION", "до первого действия", lambda c: not c.countable_external_action
)
AFTER_FIRST_ACTION = Qualifier(
    "AFTER_FIRST_ACTION",
    "после первого действия по `G24_COUNTABLE_EXTERNAL_ACTION`",
    lambda c: c.countable_external_action,
)
BEFORE_FIRST_START = Qualifier(
    "BEFORE_FIRST_START", "до первого запуска", lambda c: not c.experiment_started
)
AFTER_FIRST_START = Qualifier(
    "AFTER_FIRST_START", "`experiment_started_at` уже существует", lambda c: c.experiment_started
)
BEFORE_FIRST_USER_ACCEPTANCE = Qualifier(
    "BEFORE_FIRST_USER_ACCEPTANCE",
    "до первого `USER_ACCEPTANCE`",
    lambda c: not c.first_user_acceptance_entered,
)
PREPARATION_ACTIVE = Qualifier(
    "PREPARATION_ACTIVE",
    "подготовка не приостановлена",
    lambda c: not c.preparation_suspended,
)
PREPARATION_SUSPENDED = Qualifier(
    "PREPARATION_SUSPENDED",
    "приостановленное подготовительное состояние",
    lambda c: c.preparation_suspended,
)
SUSPENDED_BEFORE_PLANNING = Qualifier(
    "SUSPENDED_BEFORE_PLANNING",
    "приостановленное состояние до входа в `EXPERIMENT_PLANNING`",
    lambda c: c.preparation_suspended and not c.planning_entered,
)
SUSPENDED_AFTER_PLANNING = Qualifier(
    "SUSPENDED_AFTER_PLANNING",
    "приостановленное состояние после входа в `EXPERIMENT_PLANNING`",
    lambda c: c.preparation_suspended and c.planning_entered,
)
PREPARING_BEFORE_FIRST_ACCEPTANCE = Qualifier(
    "PREPARING_BEFORE_FIRST_ACCEPTANCE",
    "подготовительное состояние до первого `USER_ACCEPTANCE`",
    lambda c: not c.first_user_acceptance_entered,
)
AFTER_PLANNING_BEFORE_FIRST_ACTION = Qualifier(
    "AFTER_PLANNING_BEFORE_FIRST_ACTION",
    "после входа в Experiment Planning, но до первого действия",
    lambda c: c.planning_entered and not c.countable_external_action,
)
WORKLOAD_SUSPENDED = Qualifier(
    "WORKLOAD_SUSPENDED", "с приостановленной нагрузкой", lambda c: c.workload_suspended
)
DEFERRED_DECISION = Qualifier(
    "DEFERRED_DECISION", "в отложенном Decision Update", lambda c: c.deferred_decision_pending
)
OPERATIONAL_WAIT = Qualifier(
    "OPERATIONAL_WAIT", "в операционном ожидании", lambda c: not c.deferred_decision_pending
)
COUNTED = Qualifier("COUNTED", "`G18_COUNTED`", lambda c: c.counted, reads=("counted",))
NOT_COUNTED = Qualifier(
    "NOT_COUNTED", "`G18_COUNTED` не выполнен", lambda c: not c.counted, reads=("counted",)
)
RETURN_BEFORE_PLANNING = Qualifier(
    "RETURN_BEFORE_PLANNING",
    "возврат в `INTAKE`, `CLARIFICATION` или `FACT_UNKNOWN_MAPPING` до Planning",
    lambda c: not c.planning_entered and c.return_state in PRE_PLANNING_STATES,
    reads=("return_state",),
)
MODE_REVALIDATED = Qualifier(
    "MODE_REVALIDATED",
    "режим `REVALIDATED`",
    lambda c: c.user_acceptance_mode == "REVALIDATED",
    reads=("user_acceptance_mode",),
)
EXPENSE_INVOLVED = Qualifier("EXPENSE_INVOLVED", "при расходе", lambda c: c.expense_involved)
EXPENSE_NOT_AUTHORIZED = Qualifier(
    "EXPENSE_NOT_AUTHORIZED",
    "`G10_EXPENSE_AUTHORIZED` не выполнен",
    # An expense has to be named before its authorisation can be denied. Without
    # one the condition would hold vacuously and `03 v2.2` §10.2 строка 4 would
    # block an expense that nobody identified.
    lambda c: c.expense_involved and not c.expense_authorized,
)

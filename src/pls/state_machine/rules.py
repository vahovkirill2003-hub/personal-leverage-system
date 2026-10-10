"""RuleCatalog — the executable form of the `03 v2.1` transition tables.

`17 v0.3` §1.3 is explicit about what this module may and may not be: it is a
deterministic parse of `03`, not a second normative source. It adds no rule,
removes none, and reformulates none; where the catalogue and `03` disagree, the
catalogue is the defect.

The parse covers 78 rows over six tables, of which 77 are executable:

    §7  основной контур                      27   R01–R27
    §8  действия, возвраты и повторные гейты  20   R28–R48, минус R32
    §9  ожидания, таймауты и актуальность     16   R49–R64
    §10.1 подготовка                           6   R65–R70
    §10.2 нагрузка и расходы                   4   R71–R74
    §10.3 необратимый предел                   2   R75–R76
    §16.1 поздний внешний ответ                2   R77–R78

R32 (§8 строка 5) is a duplicate of §7 строк 3, 5 и 7 — same states, same
trigger, same `G27`, same disposition — and is withdrawn from the active
catalogue by Кирилл's decision of 7 September 2026 rather than given an
invented precedence. Its identifier is kept and never reused; the row itself is
removed in the product candidate `03 v2.2`. Active administrative dispositions:
6.

The 12 rows of `03` §11 are deliberately absent: they are negative statements,
each closed by a T20 test, and a "rule" that exists only to be refused would
give the resolver something to return.

**Source states are concrete, and overlaps are resolved one at a time.** `03`
writes some rows against a described set ("любое нетерминальное состояние после
входа в `EXPERIMENT_PLANNING`"), which is expanded here into an explicit state
set. Where such a set meets a row naming a state outright, there is **no general
rule that the named row wins**: the outcomes differ from case to case, and a
blanket precedence would silently drop guards. Each overlap is decided on its
own and recorded on the rule:

* `EXECUTION` + `STOP_TRIGGERED` — before the first action R33 applies, because
  only it demands `G22_STOP_JUSTIFIED` and the record that no
  `G24_COUNTABLE_EXTERNAL_ACTION` happened; after the first action R19 applies.
  Decided by Кирилл on 7 September 2026.
* `EVIDENCE_COLLECTION` + `STOP_TRIGGERED` — R23, which carries the same stop
  guard plus `G15_EVIDENCE_READY`. Same decision.
Two overlaps are **not** decided, and the resolver refuses on them rather than
picking a rule. An undecided overlap resolved in code is a decision made without
being taken, and the second of these would have been a consequential one:

* `PAUSED_USER` + `MATERIAL_CHANGE_DETECTED` — §8 строка 12 (R39) against §9
  строка 5 (R53). Both lead to `REVALIDATION_REQUIRED`, but their required
  records differ.
* `PAUSED_USER` + `RELEVANCE_LOST` after Planning — §9 строка 7 (R55) against the
  multi-target §9 строка 16 (R64). The outcomes differ: R55 goes straight to
  `EXPERIMENT_CLOSURE`, while R64 routes to `EVIDENCE_COLLECTION` when
  unrecorded available data exists. Silently preferring R55 would bypass that
  routing.

**Everything not written in `03` stays out of the catalogue.** A rule carries
the `03` text of its "Обязательные записи" and "Требуется подтверждение
Кирилла" columns verbatim, so a reader can check the row against its source
without leaving the file.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from pls.state_machine import ACTIVE_STATES, PAUSED_STATES, STATES
from pls.state_machine.context import (
    AFTER_FIRST_ACTION,
    AFTER_FIRST_START,
    AFTER_PLANNING,
    AFTER_PLANNING_BEFORE_FIRST_ACTION,
    ALWAYS,
    BEFORE_FIRST_ACTION,
    BEFORE_FIRST_START,
    BEFORE_FIRST_USER_ACCEPTANCE,
    BEFORE_PLANNING,
    COUNTED,
    DEFERRED_DECISION,
    EXPENSE_INVOLVED,
    EXPENSE_NOT_AUTHORIZED,
    MODE_REVALIDATED,
    NOT_COUNTED,
    OPERATIONAL_WAIT,
    PRE_PLANNING_STATES,
    PREPARATION_ACTIVE,
    PREPARATION_SUSPENDED,
    RETURN_BEFORE_PLANNING,
    SUSPENDED_AFTER_PLANNING,
    SUSPENDED_BEFORE_PLANNING,
    USER_ACCEPTANCE_MODES,
    WORKLOAD_SUSPENDED,
    Qualifier,
    ResolutionContext,
)
from pls.state_machine.guard_expr import NO_GUARDS, GuardExpr, all_of, any_of, when

#: Preparation runs from `INTAKE` to the first `USER_ACCEPTANCE` (`03` §10.1).
PREPARATION_STATES = frozenset(
    {
        "INTAKE",
        "CLARIFICATION",
        "FACT_UNKNOWN_MAPPING",
        "EXPERIMENT_PLANNING",
        "DOSSIER_ASSEMBLY",
        "TECHNICAL_REVIEW",
        "SYSTEM_ACCEPTANCE",
        "REWORK_REQUIRED",
        "REVALIDATION_REQUIRED",
        "TECHNICAL_REVIEW_ESCALATION",
    }
)

#: Every state a case can hold without being terminal.
NON_TERMINAL_STATES = ACTIVE_STATES | PAUSED_STATES

#: The three closing states of `03` §10.3, which `DAY_14_REACHED` preserves.
CLOSING_STATES = frozenset({"EVIDENCE_COLLECTION", "EXPERIMENT_CLOSURE", "DECISION_UPDATE"})

TERMINAL_STATES = frozenset({"CLOSED_COUNTED", "CLOSED_NOT_COUNTED", "REJECTED_BEFORE_EXECUTION"})


class OutcomeKind(StrEnum):
    """The five outcome kinds of `17 v0.3` §1.3. Every rule has exactly one."""

    STATE_TRANSITION = "STATE_TRANSITION"
    SELF_TRANSITION = "SELF_TRANSITION"
    ADMINISTRATIVE_DISPOSITION = "ADMINISTRATIVE_DISPOSITION"
    TERMINAL_ANNOTATION = "TERMINAL_ANNOTATION"
    LINKED_CASE_CREATION = "LINKED_CASE_CREATION"


@dataclass(frozen=True)
class Routing:
    """A multi-target rule's routing predicate (`03 v2.1` §9.1).

    The rule stays one rule. `targets` lists every admissible target, and
    `resolve` picks between them from authoritative context alone. A target
    offered by the caller is only ever compared against this result; a mismatch
    is a refusal without partial effect, never a reason to follow the caller.
    """

    name: str
    predicate_phrase: str
    resolve: Callable[[ResolutionContext], str | None]


def _routed(context: ResolutionContext) -> str | None:
    """Target computed by the routing engine from the case's own records."""
    return context.routed_target


NEAREST_SOURCE = Routing(
    "NEAREST_SOURCE", "определён ближайший источник дефекта (`03` §8)", _routed
)
CHANGE_SOURCE = Routing("CHANGE_SOURCE", "определён источник изменения (`03` §8)", _routed)
MATERIALITY = Routing(
    "MATERIALITY", "определена материальность изменения (`03` §15, §10.1)", _routed
)
RETURN_STATE = Routing(
    "RETURN_STATE",
    "зафиксированное состояние возврата паузы (`03` §9)",
    lambda c: c.return_state,
)
UNRECORDED_DATA = Routing(
    "UNRECORDED_DATA",
    "«есть незарегистрированные доступные данные» (`03 v2.1` §9.1, `PLS-068`)",
    lambda c: "EVIDENCE_COLLECTION" if c.unrecorded_available_data else "EXPERIMENT_CLOSURE",
)


@dataclass(frozen=True)
class Rule:
    """One row of a `03 v2.1` transition table in executable form."""

    id: str
    source: str
    source_states: frozenset[str]
    triggers: tuple[str, ...]
    guards: GuardExpr
    guard_text: str
    outcome_kind: OutcomeKind
    targets: tuple[str, ...]
    required_records: str
    confirmation: str
    command: str
    modes: frozenset[str] = frozenset()
    qualifier: Qualifier = ALWAYS
    routing: Routing | None = None
    creates_case: bool = False
    target_mode: str | None = None
    notes: str = ""
    excluded_states: frozenset[str] = field(default_factory=frozenset)
    trigger_qualifiers: tuple[tuple[str, Qualifier], ...] = ()
    withdrawn: str = ""

    def __post_init__(self) -> None:
        unknown = (self.source_states | frozenset(self.targets)) - STATES
        if unknown:
            raise ValueError(f"{self.id}: states outside `03`: {sorted(unknown)}")
        if self.modes - USER_ACCEPTANCE_MODES:
            raise ValueError(f"{self.id}: unknown user acceptance mode")
        if self.outcome_kind is OutcomeKind.STATE_TRANSITION and not self.targets:
            raise ValueError(f"{self.id}: a state transition needs a target")
        if self.outcome_kind is OutcomeKind.SELF_TRANSITION and self.targets:
            raise ValueError(f"{self.id}: a self transition has no target of its own")
        if len(self.targets) > 1 and self.routing is None:
            raise ValueError(f"{self.id}: a multi-target rule needs a routing predicate")
        for trigger_id, _ in self.trigger_qualifiers:
            if trigger_id not in self.triggers:
                raise ValueError(f"{self.id}: qualifier for a trigger it does not carry")

    @property
    def guard_ids(self) -> frozenset[str]:
        """Every guard this rule can demand, conditions ignored."""
        return self.guards.guard_ids

    def applies(self, trigger_id: str, context: ResolutionContext) -> bool:
        """Whether the rule admits this trigger under this context.

        The rule-wide qualifier and, where `03` qualifies one trigger of a
        multi-trigger row differently from the others, that trigger's own
        qualifier both have to hold.
        """
        if trigger_id not in self.triggers:
            return False
        if not self.qualifier(context):
            return False
        for candidate, qualifier in self.trigger_qualifiers:
            if candidate == trigger_id and not qualifier(context):
                return False
        return True

    @property
    def multi_target(self) -> bool:
        return len(self.targets) > 1

    def target_for(self, context: ResolutionContext) -> str | None:
        """The single target this rule commits to for the given context.

        `None` for outcome kinds that name no target. For a multi-target rule
        the answer comes from the routing predicate; a routing predicate that
        cannot decide yields `None`, which the executive layer must treat as a
        refusal rather than as a default.
        """
        if self.outcome_kind is OutcomeKind.SELF_TRANSITION:
            return None
        if not self.targets:
            return None
        if len(self.targets) == 1:
            return self.targets[0]
        assert self.routing is not None  # guaranteed by __post_init__
        computed = self.routing.resolve(context)
        return computed if computed in self.targets else None


def _rule(
    identifier: str,
    source: str,
    *,
    states: frozenset[str] | set[str],
    triggers: tuple[str, ...],
    guards: GuardExpr = NO_GUARDS,
    guard_text: str,
    kind: OutcomeKind = OutcomeKind.STATE_TRANSITION,
    targets: tuple[str, ...] = (),
    records: str,
    confirmation: str,
    command: str,
    modes: frozenset[str] = frozenset(),
    qualifier: Qualifier = ALWAYS,
    routing: Routing | None = None,
    creates_case: bool = False,
    target_mode: str | None = None,
    notes: str = "",
    excluded_states: frozenset[str] = frozenset(),
    trigger_qualifiers: tuple[tuple[str, Qualifier], ...] = (),
    withdrawn: str = "",
) -> Rule:
    return Rule(
        id=identifier,
        source=source,
        source_states=frozenset(states),
        triggers=triggers,
        guards=guards,
        guard_text=guard_text,
        outcome_kind=kind,
        targets=targets,
        required_records=records,
        confirmation=confirmation,
        command=command,
        modes=modes,
        qualifier=qualifier,
        routing=routing,
        creates_case=creates_case,
        target_mode=target_mode,
        notes=notes,
        excluded_states=frozenset(excluded_states),
        trigger_qualifiers=trigger_qualifiers,
        withdrawn=withdrawn,
    )


_ADMIN_RECORD = "Полная административная запись"
_ADMIN_CONFIRM = "Только если зависит от выбора Кирилла"
_ADMIN_TARGETLESS = (
    "Административная обработка входа завершена; продуктовый статус и новое"
    " состояние кейса не создаются"
)

#: `03 v2.1` §7 — основной контур, 27 правил.
_SECTION_7: tuple[Rule, ...] = (
    _rule(
        "R01",
        "03 v2.1 §7 строка 1",
        states=frozenset(),
        triggers=("CASE_SUBMITTED",),
        guard_text="Есть конкретная возможность или решение",
        targets=("INTAKE",),
        records="Сообщение, дата, материалы, baseline",
        confirmation="Нет; сообщение запускает Intake, не Execution",
        command="SubmitOpportunity",
        creates_case=True,
        notes="Единственное правило без исходного состояния: генезис кейса (`17 v0.3` §3.7)",
    ),
    _rule(
        "R02",
        "03 v2.1 §7 строка 2",
        states={"INTAKE"},
        triggers=("INTAKE_ACCEPTED",),
        guards=all_of("G01_SCOPE"),
        guard_text="`G01_SCOPE`",
        targets=("CLARIFICATION",),
        records="Вопрос, scope, актуальность",
        confirmation="Да, если вопрос существенно переформулирован",
        command="CompleteStage",
    ),
    _rule(
        "R03",
        "03 v2.1 §7 строка 3",
        states={"INTAKE"},
        qualifier=PREPARATION_ACTIVE,
        triggers=("PRE_EXPERIMENT_DISMISSED",),
        guards=all_of("G27_PRE_EXPERIMENT_DISMISSIBLE"),
        guard_text="`G27_PRE_EXPERIMENT_DISMISSIBLE`",
        kind=OutcomeKind.ADMINISTRATIVE_DISPOSITION,
        records=(
            "Полная административная запись; отсутствие внешнего действия, расхода и обязательства"
        ),
        confirmation=_ADMIN_CONFIRM,
        command="DismissPreExperiment",
        notes=_ADMIN_TARGETLESS,
    ),
    _rule(
        "R04",
        "03 v2.1 §7 строка 4",
        states={"CLARIFICATION"},
        triggers=("CLARIFICATION_COMPLETED",),
        guards=all_of("G02_CLARIFIED"),
        guard_text="`G02_CLARIFIED`",
        targets=("FACT_UNKNOWN_MAPPING",),
        records="Цель, ставка, альтернативы, ограничения",
        confirmation="Да для существенных интерпретаций",
        command="CompleteStage",
    ),
    _rule(
        "R05",
        "03 v2.1 §7 строка 5",
        states={"CLARIFICATION"},
        qualifier=PREPARATION_ACTIVE,
        triggers=("PRE_EXPERIMENT_DISMISSED",),
        guards=all_of("G27_PRE_EXPERIMENT_DISMISSIBLE"),
        guard_text="`G27_PRE_EXPERIMENT_DISMISSIBLE`",
        kind=OutcomeKind.ADMINISTRATIVE_DISPOSITION,
        records=_ADMIN_RECORD,
        confirmation=_ADMIN_CONFIRM,
        command="DismissPreExperiment",
        notes=_ADMIN_TARGETLESS,
    ),
    _rule(
        "R06",
        "03 v2.1 §7 строка 6",
        states={"FACT_UNKNOWN_MAPPING"},
        triggers=("MAP_COMPLETED",),
        guards=all_of("G03_MAP_READY"),
        guard_text="`G03_MAP_READY`",
        targets=("EXPERIMENT_PLANNING",),
        records="Карта, источники, даты, неизвестное",
        confirmation="Да для личных фактов и спорных трактовок",
        command="CompleteStage",
    ),
    _rule(
        "R07",
        "03 v2.1 §7 строка 7",
        states={"FACT_UNKNOWN_MAPPING"},
        qualifier=PREPARATION_ACTIVE,
        triggers=("PRE_EXPERIMENT_DISMISSED",),
        guards=all_of("G27_PRE_EXPERIMENT_DISMISSIBLE"),
        guard_text="`G27_PRE_EXPERIMENT_DISMISSIBLE`",
        kind=OutcomeKind.ADMINISTRATIVE_DISPOSITION,
        records=_ADMIN_RECORD,
        confirmation=_ADMIN_CONFIRM,
        command="DismissPreExperiment",
        notes=_ADMIN_TARGETLESS,
    ),
    _rule(
        "R08",
        "03 v2.1 §7 строка 8",
        states={"EXPERIMENT_PLANNING"},
        triggers=("PLAN_COMPLETED",),
        guards=all_of("G04_PLAN_READY"),
        guard_text="`G04_PLAN_READY`",
        targets=("DOSSIER_ASSEMBLY",),
        records="Гипотеза, действия, доказательства, условия, срок, лимиты",
        confirmation="Да для компромисса, лимита или расхода",
        command="CompleteStage",
    ),
    _rule(
        "R09",
        "03 v2.1 §7 строка 9",
        states={"DOSSIER_ASSEMBLY"},
        triggers=("DOSSIER_READY",),
        guards=all_of("G05_DOSSIER_READY"),
        guard_text="`G05_DOSSIER_READY`",
        targets=("TECHNICAL_REVIEW",),
        records="Версия и пробелы",
        confirmation="Нет",
        command="PublishRevision",
    ),
    _rule(
        "R10",
        "03 v2.1 §7 строка 10",
        states={"TECHNICAL_REVIEW"},
        triggers=("TECH_REVIEW_PASSED",),
        guards=all_of("G06_TECH_PASSED"),
        guard_text="`G06_TECH_PASSED`",
        targets=("SYSTEM_ACCEPTANCE",),
        records="Отчёт и версия",
        confirmation="Нет",
        command="CommitGateRecord",
    ),
    _rule(
        "R11",
        "03 v2.1 §7 строка 11",
        states={"SYSTEM_ACCEPTANCE"},
        triggers=("SYSTEM_ACCEPTED",),
        guards=all_of("G06_TECH_PASSED"),
        guard_text="`G06_TECH_PASSED`; контракт выполнен",
        targets=("USER_ACCEPTANCE",),
        records="Результат, версия, режим",
        confirmation="Нет на переход",
        command="CommitGateRecord",
        notes="Режим цели — `INITIAL` или `REVALIDATED` по истории приёмок кейса",
    ),
    _rule(
        "R12",
        "03 v2.1 §7 строка 12",
        states={"SYSTEM_ACCEPTANCE"},
        triggers=("SYSTEM_ACCEPTED_WITH_GAPS",),
        guards=all_of("G06_TECH_PASSED"),
        guard_text="`G06_TECH_PASSED`; только допустимые пробелы",
        targets=("USER_ACCEPTANCE",),
        records="Каждый пробел, влияние и версия",
        confirmation="Нет; Кирилл принимает пробелы отдельно",
        command="CommitGateRecord",
        notes="Режим цели — `INITIAL` или `REVALIDATED` по истории приёмок кейса",
    ),
    _rule(
        "R13",
        "03 v2.1 §7 строка 13",
        states={"USER_ACCEPTANCE"},
        modes=frozenset({"INITIAL", "REVALIDATED"}),
        qualifier=BEFORE_FIRST_START,
        triggers=("USER_ACCEPTED",),
        guards=all_of(
            "G07_SYSTEM_ACCEPTED",
            "G08_FULL_USER_ACCEPTED",
            "G28_EXPERIMENT_STARTABLE",
            when(MODE_REVALIDATED, "G13_REPEAT_GATES_COMPLETE"),
        ),
        guard_text=(
            "`G07_SYSTEM_ACCEPTED`, `G08_FULL_USER_ACCEPTED`, `G28_EXPERIMENT_STARTABLE`;"
            " для `REVALIDATED` также `G13_REPEAT_GATES_COMPLETE`"
        ),
        targets=("EXECUTION",),
        records=(
            "Версия, действия, пакеты, пробелы, расходы; неизменяемые"
            " `experiment_started_at`, принятая длительность, плановый и абсолютный deadlines"
        ),
        confirmation="Да, явно",
        command="ConsumeDecisionIntent",
        notes="Однократное `EXPERIMENT_STARTED` сопровождает `USER_ACCEPTED` (`03` §10.3)",
    ),
    _rule(
        "R14",
        "03 v2.1 §7 строка 14",
        states={"USER_ACCEPTANCE"},
        modes=frozenset({"REVALIDATED"}),
        qualifier=AFTER_FIRST_START,
        triggers=("USER_ACCEPTED",),
        guards=all_of(
            "G07_SYSTEM_ACCEPTED",
            "G08_FULL_USER_ACCEPTED",
            "G13_REPEAT_GATES_COMPLETE",
            "G20_WITHIN_TIMEBOX",
        ),
        guard_text=(
            "`G07_SYSTEM_ACCEPTED`, `G08_FULL_USER_ACCEPTED`, `G13_REPEAT_GATES_COMPLETE`,"
            " `G20_WITHIN_TIMEBOX`; `experiment_started_at` уже существует"
        ),
        targets=("EXECUTION",),
        records="Версия, срок, действия, пакеты, пробелы, расходы; исходный старт без сброса",
        confirmation="Да, явно",
        command="ConsumeDecisionIntent",
    ),
    _rule(
        "R15",
        "03 v2.1 §7 строка 15",
        states={"USER_ACCEPTANCE"},
        modes=frozenset({"INITIAL"}),
        triggers=("USER_REJECTED",),
        guards=all_of("G25_INITIAL_REJECTION_ONLY"),
        guard_text="`G25_INITIAL_REJECTION_ONLY`",
        targets=("REJECTED_BEFORE_EXECUTION",),
        records="Окончательный отказ, причина, версия, отсутствие прежней приёмки/действия",
        confirmation="Да, явно",
        command="ConsumeDecisionIntent",
    ),
    _rule(
        "R16",
        "03 v2.1 §7 строка 16",
        states={"USER_ACCEPTANCE"},
        modes=frozenset({"REVALIDATED", "RESUMPTION_ONLY"}),
        triggers=("USER_REJECTED",),
        guard_text="Досье ранее принималось",
        targets=("EXPERIMENT_CLOSURE",),
        records="Отзыв продолжения, история приёмки, действия/их отсутствие, обязательства",
        confirmation="Да, явно",
        command="ConsumeDecisionIntent",
    ),
    _rule(
        "R17",
        "03 v2.1 §7 строка 17",
        states={"EXECUTION"},
        qualifier=BEFORE_FIRST_ACTION,
        triggers=("LAUNCH_WITHDRAWN",),
        guard_text=(
            "Досье ранее принято; действие по `G24_COUNTABLE_EXTERNAL_ACTION` ещё не выполнено"
        ),
        targets=("EXPERIMENT_CLOSURE",),
        records="Отзыв запуска, версия, отсутствие действия, ресурсы и обязательства",
        confirmation="Да, явно",
        command="ConsumeDecisionIntent",
    ),
    _rule(
        "R18",
        "03 v2.1 §7 строка 18",
        states={"EXECUTION"},
        triggers=("EXTERNAL_ACTION_COMPLETED",),
        guards=all_of(
            any_of("G08_FULL_USER_ACCEPTED", "G12_RESUMPTION_ONLY_ACCEPTED"),
            "G09_ACTION_AUTHORIZED",
            when(EXPENSE_INVOLVED, "G10_EXPENSE_AUTHORIZED"),
        ),
        guard_text=(
            "`G08_FULL_USER_ACCEPTED` или `G12_RESUMPTION_ONLY_ACCEPTED`;"
            " `G09_ACTION_AUTHORIZED`; при расходе `G10_EXPENSE_AUTHORIZED`"
        ),
        targets=("EVIDENCE_COLLECTION",),
        records=(
            "Действие, подтверждение, адресат/система, след/свидетельство, время, расход, результат"
        ),
        confirmation="Да заранее; повторно не нужно внутри действующего бесплатного пакета",
        command="RecordExternalAction",
    ),
    _rule(
        "R19",
        "03 v2.1 §7 строка 19",
        states={"EXECUTION"},
        triggers=(
            "SUCCESS_TRIGGERED",
            "REVIEW_TRIGGERED",
            "STOP_TRIGGERED",
            "EXPERIMENT_DEADLINE_REACHED",
        ),
        guard_text="Основание зарегистрировано; будущие действия остановлены",
        targets=("EVIDENCE_COLLECTION",),
        trigger_qualifiers=(("STOP_TRIGGERED", AFTER_FIRST_ACTION),),
        records="Событие, время, данные, остаток ресурсов",
        confirmation="Нет на остановку",
        command="RecordConditionOutcome",
        notes=(
            "Единственное правило каталога с несколькими триггерами одной строки `03`."
            " `STOP_TRIGGERED` квалифицирован отдельно: до первого действия остановку"
            " ведёт R33 с `G22_STOP_JUSTIFIED`, после — эта строка (решение Кирилла от"
            " 7 сентября 2026)"
        ),
    ),
    _rule(
        "R20",
        "03 v2.1 §7 строка 20",
        states={"EVIDENCE_COLLECTION"},
        triggers=("EVIDENCE_READY",),
        guards=all_of("G15_EVIDENCE_READY", "G09_ACTION_AUTHORIZED", "G20_WITHIN_TIMEBOX"),
        guard_text=(
            "`G15_EVIDENCE_READY`, `G09_ACTION_AUTHORIZED`, `G20_WITHIN_TIMEBOX`;"
            " review/stop не сработали"
        ),
        targets=("EXECUTION",),
        records="Свидетельство, состояние условий, следующее действие",
        confirmation="Нет, если полномочие ещё действует",
        command="RecordEvidence",
    ),
    _rule(
        "R21",
        "03 v2.1 §7 строка 21",
        states={"EVIDENCE_COLLECTION"},
        triggers=("REVIEW_TRIGGERED",),
        guards=all_of("G15_EVIDENCE_READY"),
        guard_text="`G15_EVIDENCE_READY`; review зарегистрирована",
        targets=("REVIEW_CONDITION_HANDLING",),
        records="Условие, доказательства, остаток срока/ресурсов",
        confirmation="Нет на остановку",
        command="RecordConditionOutcome",
    ),
    _rule(
        "R22",
        "03 v2.1 §7 строка 22",
        states={"EVIDENCE_COLLECTION"},
        triggers=("SUCCESS_TRIGGERED",),
        guards=all_of("G15_EVIDENCE_READY"),
        guard_text="`G15_EVIDENCE_READY`; success проверяемо выполнена",
        targets=("EXPERIMENT_CLOSURE",),
        records="Условие, доказательства, дата",
        confirmation="Нет",
        command="RecordConditionOutcome",
    ),
    _rule(
        "R23",
        "03 v2.1 §7 строка 23",
        states={"EVIDENCE_COLLECTION"},
        triggers=("STOP_TRIGGERED",),
        guards=all_of("G15_EVIDENCE_READY", "G22_STOP_JUSTIFIED"),
        guard_text="`G15_EVIDENCE_READY`, `G22_STOP_JUSTIFIED`",
        targets=("EXPERIMENT_CLOSURE",),
        records="Условие, данные и обязательства",
        confirmation="Нет на остановку",
        command="RecordConditionOutcome",
    ),
    _rule(
        "R24",
        "03 v2.1 §7 строка 24",
        states={"EVIDENCE_COLLECTION"},
        triggers=("EXPERIMENT_DEADLINE_REACHED",),
        guard_text="Принятый срок наступил",
        targets=("EXPERIMENT_CLOSURE",),
        records="Срок, данные, пропуски, обязательства",
        confirmation="Нет",
        command="FireTimer",
    ),
    _rule(
        "R25",
        "03 v2.1 §7 строка 25",
        states={"EXPERIMENT_CLOSURE"},
        triggers=("CLOSURE_COMPLETED",),
        guards=all_of("G16_CLOSURE_COMPLETE", "G19_NO_OUTSTANDING_OBLIGATIONS"),
        guard_text="`G16_CLOSURE_COMPLETE`, `G19_NO_OUTSTANDING_OBLIGATIONS`",
        targets=("DECISION_UPDATE",),
        records="Closure Report, baseline, предварительный статус",
        confirmation="Да для личных фактов и обязательств",
        command="CompleteClosure",
    ),
    _rule(
        "R26",
        "03 v2.1 §7 строка 26",
        states={"DECISION_UPDATE"},
        qualifier=COUNTED,
        triggers=("DECISION_RECORDED",),
        guards=all_of("G17_DECISION_UPDATE_COMPLETE", "G18_COUNTED"),
        guard_text="`G17_DECISION_UPDATE_COMPLETE`, `G18_COUNTED`",
        targets=("CLOSED_COUNTED",),
        records="Решение, уверенность, следующий шаг и доказательство зачёта",
        confirmation="Да, явно",
        command="CommitDecisionUpdate",
    ),
    _rule(
        "R27",
        "03 v2.1 §7 строка 27",
        states={"DECISION_UPDATE"},
        qualifier=NOT_COUNTED,
        triggers=("DECISION_RECORDED",),
        guards=all_of("G17_DECISION_UPDATE_COMPLETE"),
        guard_text="`G17_DECISION_UPDATE_COMPLETE`; `G18_COUNTED` не выполнен",
        targets=("CLOSED_NOT_COUNTED",),
        records="Решение, причина незачёта и следующий шаг",
        confirmation="Да, явно",
        command="CommitDecisionUpdate",
    ),
)


#: `03 v2.1` §8 — действия, возвраты и повторные гейты, 21 правило.
_SECTION_8: tuple[Rule, ...] = (
    _rule(
        "R28",
        "03 v2.1 §8 строка 1",
        states={"EXECUTION"},
        triggers=("TR_ACTION_WITHIN_PACKAGE",),
        guards=all_of("G09_ACTION_AUTHORIZED", "G11_PACKAGE_IN_BOUNDS"),
        guard_text="`G09_ACTION_AUTHORIZED`, `G11_PACKAGE_IN_BOUNDS`; расхода нет",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Проверка границ, действие и ожидаемое доказательство",
        confirmation="Нет повторного подтверждения",
        command="RecordExternalAction",
    ),
    _rule(
        "R29",
        "03 v2.1 §8 строка 2",
        states={"EXECUTION"},
        triggers=("TR_ACTION_OUTSIDE_PACKAGE_AUTHORIZED",),
        guards=all_of("G09_ACTION_AUTHORIZED"),
        guard_text="Есть индивидуальный `G09_ACTION_AUTHORIZED`; расхода нет",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Действие, адресат, данные, риск, подтверждение",
        confirmation="Да заранее",
        command="RecordExternalAction",
    ),
    _rule(
        "R30",
        "03 v2.1 §8 строка 3",
        states={"EXECUTION"},
        triggers=("EXPENSE_REQUESTED",),
        guards=all_of("G10_EXPENSE_AUTHORIZED"),
        guard_text="`G10_EXPENSE_AUTHORIZED`",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Сумма, назначение, риск, подтверждение, факт",
        confirmation="Да, для каждого расхода",
        command="RequestExpense",
    ),
    _rule(
        "R31",
        "03 v2.1 §8 строка 4",
        states={"EXECUTION"},
        triggers=("PLANNED_ACTION_SKIPPED",),
        guard_text="Пропуск зафиксирован",
        targets=("EVIDENCE_COLLECTION",),
        records="Причина и влияние на сигнал",
        confirmation="Да, если это остановка или изменение плана",
        command="SkipPlannedAction",
    ),
    _rule(
        "R32",
        "03 v2.1 §8 строка 5",
        states=PRE_PLANNING_STATES,
        qualifier=BEFORE_PLANNING,
        triggers=("PRE_EXPERIMENT_DISMISSED",),
        guards=all_of("G27_PRE_EXPERIMENT_DISMISSIBLE"),
        guard_text="`G27_PRE_EXPERIMENT_DISMISSIBLE`",
        kind=OutcomeKind.ADMINISTRATIVE_DISPOSITION,
        records=_ADMIN_RECORD,
        confirmation=_ADMIN_CONFIRM,
        command="DismissPreExperiment",
        withdrawn=(
            "Дублирующая строка, а не отдельное исполнимое правило: §8 строка 5 повторяет"
            " §7 строки 3, 5 и 7 для тех же состояний, того же триггера и того же `G27`."
            " Решение Кирилла от 7 сентября 2026: R32 выведен из активного каталога,"
            " идентификатор сохранён и не переиспользуется; строка удаляется в"
            " продуктовом кандидате `03 v2.2`"
        ),
        notes="Выведен из активного каталога; активная развязка — R03/R05/R07 и R69",
    ),
    _rule(
        "R33",
        "03 v2.1 §8 строка 6",
        states=NON_TERMINAL_STATES,
        excluded_states=frozenset({"EVIDENCE_COLLECTION"}),
        qualifier=AFTER_PLANNING_BEFORE_FIRST_ACTION,
        triggers=("STOP_TRIGGERED",),
        guards=all_of("G22_STOP_JUSTIFIED"),
        guard_text="`G22_STOP_JUSTIFIED`; основание зарегистрировано",
        targets=("EVIDENCE_COLLECTION",),
        records=(
            "Условие, данные, отсутствие `G24_COUNTABLE_EXTERNAL_ACTION`, предварительный незачёт"
        ),
        confirmation="Нет на безопасную остановку",
        command="RecordConditionOutcome",
        notes=(
            "Развязка с §7 (решение Кирилла от 7 сентября 2026): `EXECUTION` +"
            " `STOP_TRIGGERED` до первого действия — это R33, потому что только он"
            " требует `G22_STOP_JUSTIFIED` и фиксацию отсутствия"
            " `G24_COUNTABLE_EXTERNAL_ACTION`; после первого действия — R19."
            " `EVIDENCE_COLLECTION` исключено: его называет поимённо §7 строка 23 (R23)"
        ),
    ),
    _rule(
        "R34",
        "03 v2.1 §8 строка 7",
        states={"TECHNICAL_REVIEW"},
        triggers=("TECH_REVIEW_RETURNED",),
        guard_text=("За всю жизнь этого кейса было менее двух Gate Records `TECH_REVIEW_RETURNED`"),
        targets=("REWORK_REQUIRED",),
        records="Дефект, критичность, критерий, номер, версия и накопительный счётчик кейса",
        confirmation="Нет",
        command="CommitGateRecord",
    ),
    _rule(
        "R35",
        "03 v2.1 §8 строка 8",
        states={"TECHNICAL_REVIEW"},
        triggers=("THIRD_MANDATORY_DEFECT",),
        guard_text=(
            "За всю жизнь кейса уже было два обычных возврата и открыт любой критический"
            " или обязательный дефект"
        ),
        targets=("TECHNICAL_REVIEW_ESCALATION",),
        records="История возвратов, открытые дефекты, попытки, влияние, варианты",
        confirmation="Нет на эскалацию",
        command="CommitGateRecord",
    ),
    _rule(
        "R36",
        "03 v2.1 §8 строка 9",
        states={"SYSTEM_ACCEPTANCE"},
        triggers=("SYSTEM_RETURNED",),
        guard_text="Есть обязательный/критичный пробел",
        targets=("REWORK_REQUIRED",),
        records="Причина, источник, критичность, версия",
        confirmation="Нет",
        command="CommitGateRecord",
    ),
    _rule(
        "R37",
        "03 v2.1 §8 строка 10",
        states={"USER_ACCEPTANCE"},
        triggers=("USER_RETURNED",),
        guard_text="Есть явные замечания",
        targets=("REWORK_REQUIRED",),
        records="Замечания, материальность, результат",
        confirmation="Да",
        command="ConsumeDecisionIntent",
    ),
    _rule(
        "R38",
        "03 v2.1 §8 строка 11",
        states={"REWORK_REQUIRED"},
        triggers=("TR_REWORK_ROUTED",),
        guard_text="Определён ближайший источник",
        targets=(
            "INTAKE",
            "CLARIFICATION",
            "FACT_UNKNOWN_MAPPING",
            "EXPERIMENT_PLANNING",
            "DOSSIER_ASSEMBLY",
        ),
        routing=NEAREST_SOURCE,
        records="Маршрут, версия, причина, критерий исправления",
        confirmation="По содержанию изменения",
        command="RouteRework",
    ),
    _rule(
        "R39",
        "03 v2.3 §8 строка 12",
        states=NON_TERMINAL_STATES,
        excluded_states=frozenset({"PAUSED_USER"}),
        triggers=("MATERIAL_CHANGE_DETECTED",),
        guard_text="Изменение входит в раздел 15",
        targets=("REVALIDATION_REQUIRED",),
        records="Изменение, затронутые действия, аннулированные подтверждения",
        confirmation="Нет на остановку; да на новую версию",
        command="DetectMaterialChange",
        notes=(
            "`PAUSED_USER` исключён текстом самой строки `03 v2.3` §8 12 (`PLS-085`), а не"
            " правилом приоритета: вход «`PAUSED_USER` + `MATERIAL_CHANGE_DETECTED`»"
            " разрешается строкой §9 5 (R53), которая несёт оба guard-условия и"
            " объединённые обязательные записи. Общего правила «поимённая строка"
            " вытесняет описанное множество» нет и не вводится (`PLS-080`)"
        ),
    ),
    _rule(
        "R40",
        "03 v2.1 §8 строка 13",
        states={"REVALIDATION_REQUIRED"},
        triggers=("TR_REVALIDATION_ROUTED",),
        guard_text="Определён источник изменения",
        targets=("INTAKE", "CLARIFICATION", "FACT_UNKNOWN_MAPPING", "EXPERIMENT_PLANNING"),
        routing=CHANGE_SOURCE,
        records="Изменение, маршрут и обязательность трёх гейтов",
        confirmation="По содержанию изменения",
        command="RouteRevalidation",
    ),
    _rule(
        "R41",
        "03 v2.1 §8 строка 14",
        states={"TECHNICAL_REVIEW_ESCALATION"},
        triggers=("TR_ESCALATION_RESOLUTION_CHOSEN",),
        guard_text="Дефект не принимается как есть",
        targets=("REWORK_REQUIRED",),
        records="Выбор, ресурс, границы, критерий",
        confirmation="Да",
        command="ResolveEscalation",
    ),
    _rule(
        "R42",
        "03 v2.1 §8 строка 15",
        states={"TECHNICAL_REVIEW_ESCALATION"},
        triggers=("REVIEWER_RECLASSIFIED_GAP",),
        guard_text=(
            "Ревьюер обосновал, почему дефект некритичен и может быть раскрытым пробелом;"
            " запрещённые категории исключены"
        ),
        targets=("TECHNICAL_REVIEW",),
        records="Автор переклассификации, основания, влияние и раскрытие",
        confirmation="Нет на переклассификацию; пробел позднее принимает Кирилл",
        command="ReclassifyDefect",
    ),
    _rule(
        "R43",
        "03 v2.1 §8 строка 16",
        states={"TECHNICAL_REVIEW_ESCALATION"},
        triggers=("TR_ESCALATION_CLOSURE_CHOSEN",),
        guard_text="Исправление/сужение/данные/ресурс нецелесообразны",
        targets=("EXPERIMENT_CLOSURE",),
        records="Решение, причина, действия и обязательства",
        confirmation="Да",
        command="ResolveEscalation",
    ),
    _rule(
        "R44",
        "03 v2.1 §8 строка 17",
        states={"REVIEW_CONDITION_HANDLING"},
        triggers=("TR_REVIEW_CONTINUE_UNCHANGED",),
        guards=all_of("G21_REVIEW_RESOLVED", "G20_WITHIN_TIMEBOX"),
        guard_text="`G21_REVIEW_RESOLVED`; версия неизменна; `G20_WITHIN_TIMEBOX`",
        targets=("USER_ACCEPTANCE",),
        target_mode="RESUMPTION_ONLY",
        records="Причина, версия, оставшиеся действия, срок, ресурсы",
        confirmation="Да в следующем состоянии",
        command="RecordConditionOutcome",
    ),
    _rule(
        "R45",
        "03 v2.1 §8 строка 18",
        states={"USER_ACCEPTANCE"},
        modes=frozenset({"RESUMPTION_ONLY"}),
        triggers=("RESUMPTION_CONFIRMED",),
        guards=all_of(
            "G12_RESUMPTION_ONLY_ACCEPTED", "G14_FRESHNESS_CHECKED", "G20_WITHIN_TIMEBOX"
        ),
        guard_text=(
            "`G12_RESUMPTION_ONLY_ACCEPTED`, `G14_FRESHNESS_CHECKED`, `G20_WITHIN_TIMEBOX`"
        ),
        targets=("EXECUTION",),
        records="Продолжение, версия, действия, срок, ресурсы",
        confirmation="Да, явно; полной переоценки неизменённого досье нет",
        command="ConsumeDecisionIntent",
    ),
    _rule(
        "R46",
        "03 v2.1 §8 строка 19",
        states={"REVIEW_CONDITION_HANDLING"},
        triggers=("TR_REVIEW_REPLAN_MATERIAL",),
        guards=all_of("G21_REVIEW_RESOLVED"),
        guard_text="`G21_REVIEW_RESOLVED`; изменение материально",
        targets=("REVALIDATION_REQUIRED",),
        records="Решение, изменение и точка возврата",
        confirmation="Да",
        command="RecordConditionOutcome",
    ),
    _rule(
        "R47",
        "03 v2.1 §8 строка 20",
        states={"REVIEW_CONDITION_HANDLING"},
        triggers=("TR_REVIEW_CLOSE_STOP_OR_INCONCLUSIVE",),
        guards=all_of("G22_STOP_JUSTIFIED"),
        guard_text="Для stop `G22_STOP_JUSTIFIED`; данные достаточны для честного Closure",
        targets=("EXPERIMENT_CLOSURE",),
        records="Выбор, данные, предварительный зачёт",
        confirmation="Да",
        command="RecordConditionOutcome",
    ),
    _rule(
        "R48",
        "03 v2.1 §8 строка 21",
        states={"EXPERIMENT_CLOSURE"},
        triggers=("TR_UNRECORDED_EVIDENCE_FOUND",),
        guard_text="Нового внешнего действия не требуется",
        targets=("EVIDENCE_COLLECTION",),
        records="Свидетельство и причина возврата",
        confirmation="Только для личных/чувствительных данных",
        command="RecordEvidence",
    ),
)


#: `03 v2.1` §9 — ожидания, таймауты и актуальность, 16 правил.
_SECTION_9: tuple[Rule, ...] = (
    _rule(
        "R49",
        "03 v2.1 §9 строка 1",
        states=ACTIVE_STATES,
        triggers=("USER_WAIT_24H",),
        guard_text="Блокирующего ответа нет 24 часа",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Запрос и единственное напоминание",
        confirmation="Нет",
        command="FireTimer",
        notes="«Активное состояние, ожидающее Кирилла» — ожидание проверяет guard строки",
    ),
    _rule(
        "R50",
        "03 v2.1 §9 строка 2",
        states=ACTIVE_STATES,
        triggers=("USER_WAIT_72H",),
        guard_text="Ответа нет 72 часа",
        targets=("PAUSED_USER",),
        records="Причина, запрос, напоминание, состояние возврата",
        confirmation="Нет; молчание не согласие",
        command="FireTimer",
    ),
    _rule(
        "R51",
        "03 v2.1 §9 строка 3",
        states={"USER_ACCEPTANCE"},
        triggers=("USER_DEFERRED",),
        guard_text="Есть явная отсрочка и дата/условие",
        targets=("PAUSED_USER",),
        records="Условие, дата, причина, состояние возврата",
        confirmation="Да",
        command="ConsumeDecisionIntent",
    ),
    _rule(
        "R52",
        "03 v2.1 §9 строка 4",
        states={"PAUSED_USER"},
        triggers=("TR_USER_RESPONSE_RECEIVED",),
        guards=all_of("G14_FRESHNESS_CHECKED"),
        guard_text=("`G14_FRESHNESS_CHECKED`; нет материального изменения/потери актуальности"),
        targets=tuple(sorted(ACTIVE_STATES)),
        routing=RETURN_STATE,
        records="Ответ, freshness check, действующие подтверждения",
        confirmation="Да, если ответ содержит решение",
        command="ResumeFromPause",
        notes="Цель — зафиксированное состояние возврата паузы, не выбор вызывающей стороны",
    ),
    _rule(
        "R53",
        "03 v2.3 §9 строка 5",
        states={"PAUSED_USER"},
        triggers=("MATERIAL_CHANGE_DETECTED",),
        guard_text="Freshness check выявил изменение; изменение входит в раздел 15",
        targets=("REVALIDATION_REQUIRED",),
        records=(
            "Изменение, аннулированные гейты, затронутые действия, аннулированные подтверждения"
        ),
        confirmation="Нет на остановку; да на новую версию",
        command="DetectMaterialChange",
        notes=(
            "`PLS-085` развёл пересечение с §8 строкой 12 (R39) в пользу настоящей строки"
            " и перенёс в неё требования обеих: материальность по разделу 15 — к"
            " freshness check, «затронутые действия» и «аннулированные подтверждения» — к"
            " «аннулированным гейтам», требование подтверждения новой версии. Ни одна"
            " запись и ни одно требование подтверждения прежних строк не потеряны"
        ),
    ),
    _rule(
        "R54",
        "03 v2.1 §9 строка 6",
        states={"PAUSED_USER"},
        qualifier=RETURN_BEFORE_PLANNING,
        triggers=("RELEVANCE_LOST",),
        guards=all_of("G27_PRE_EXPERIMENT_DISMISSIBLE"),
        guard_text="`G27_PRE_EXPERIMENT_DISMISSIBLE`",
        kind=OutcomeKind.ADMINISTRATIVE_DISPOSITION,
        records=_ADMIN_RECORD,
        confirmation="Да, если зависит от выбора Кирилла",
        command="DismissPreExperiment",
        notes=(
            "Административная обработка завершена с disposition `PRE_EXPERIMENT_DISMISSED`;"
            " новое состояние/статус не создаются"
        ),
    ),
    _rule(
        "R55",
        "03 v2.3 §9 строка 7",
        states={"PAUSED_USER"},
        qualifier=AFTER_PLANNING,
        triggers=("RELEVANCE_LOST",),
        guard_text=(
            "Потеря актуальности подтверждена; целевое состояние вычислено routing policy §9.1"
        ),
        targets=("EVIDENCE_COLLECTION", "EXPERIMENT_CLOSURE"),
        routing=UNRECORDED_DATA,
        records=(
            "Основание, дата, действие/его отсутствие, данные, обязательства; вычисленная"
            " цель, значение предиката и прочитанные авторитетные записи"
        ),
        confirmation="Да, если зависит от решения Кирилла",
        command="RecordRelevanceOutcome",
        notes=(
            "`PLS-085` привёл строку к multi-target: прямое закрытие снимало заход в"
            " `EVIDENCE_COLLECTION` именно там, где предикат `PLS-068` истинен, то есть"
            " теряло полученные внешние данные. Собственная запись «действие/его"
            " отсутствие» сохранена — у §9 строки 16 её нет"
        ),
    ),
    _rule(
        "R56",
        "03 v2.1 §9 строка 8",
        states={"EVIDENCE_COLLECTION", "REVIEW_CONDITION_HANDLING"},
        triggers=("EXTERNAL_WAIT_STARTED",),
        guard_text="Зависимость, срок и ожидаемое доказательство определены",
        targets=("PAUSED_EXTERNAL",),
        records="Зависимость, контрольный срок, 14-дневный предел, возврат",
        confirmation="Да, если ожидание заменяет принятый шаг",
        command="StartExternalWait",
    ),
    _rule(
        "R57",
        "03 v2.1 §9 строка 9",
        states={"PAUSED_EXTERNAL"},
        qualifier=OPERATIONAL_WAIT,
        triggers=("EXTERNAL_RESPONSE_RECEIVED",),
        guards=all_of("G14_FRESHNESS_CHECKED"),
        guard_text=(
            "`G14_FRESHNESS_CHECKED`; ответ относится к текущему эксперименту; день 14 не достигнут"
        ),
        targets=("EVIDENCE_COLLECTION",),
        records="Ответ, источник, дата, актуальность, остаток срока",
        confirmation="Нет для регистрации; да перед новым действием",
        command="RecordExternalResponse",
    ),
    _rule(
        "R58",
        "03 v2.1 §9 строка 10",
        states={"PAUSED_EXTERNAL"},
        qualifier=OPERATIONAL_WAIT,
        triggers=("EXTERNAL_CONTROL_DEADLINE_REACHED",),
        guard_text="Наступил контрольный срок",
        targets=("REVIEW_CONDITION_HANDLING",),
        records="Таймаут, данные, остаток срока и ресурсов",
        confirmation="Нет на переход; да для дальнейшего решения",
        command="FireTimer",
    ),
    _rule(
        "R59",
        "03 v2.1 §9 строка 11",
        states={"DECISION_UPDATE"},
        triggers=("DECISION_DEFERRED_BY_USER",),
        guard_text="Есть условие, крайняя дата, ответственный, действие и fallback",
        targets=("PAUSED_USER",),
        records="Пять параметров и возврат `DECISION_UPDATE`",
        confirmation="Да",
        command="CommitDecisionUpdate",
    ),
    _rule(
        "R60",
        "03 v2.1 §9 строка 12",
        states={"DECISION_UPDATE"},
        triggers=("DECISION_DEFERRED_BY_EXTERNAL",),
        guard_text="Те же пять параметров",
        targets=("PAUSED_EXTERNAL",),
        records="Пять параметров, тип ожидания `DEFERRED_DECISION`, возврат `DECISION_UPDATE`",
        confirmation="Да",
        command="CommitDecisionUpdate",
    ),
    _rule(
        "R61",
        "03 v2.1 §9 строка 13",
        states={"PAUSED_USER", "PAUSED_EXTERNAL"},
        qualifier=DEFERRED_DECISION,
        triggers=("TR_DEFERRED_CONDITION_MET",),
        guards=all_of("G14_FRESHNESS_CHECKED"),
        guard_text="`G14_FRESHNESS_CHECKED`; условие проверяемо",
        targets=("DECISION_UPDATE",),
        records="Доказательство и варианты",
        confirmation="Да для итогового решения",
        command="ResumeFromPause",
    ),
    _rule(
        "R62",
        "03 v2.1 §9 строка 14",
        states={"PAUSED_USER", "PAUSED_EXTERNAL"},
        qualifier=DEFERRED_DECISION,
        triggers=("DEFERRED_DECISION_DEADLINE_REACHED",),
        guard_text="Крайняя дата наступила",
        targets=("DECISION_UPDATE",),
        records="Ненаступление условия и заранее заданный fallback",
        confirmation="Да для фиксации решения",
        command="FireTimer",
    ),
    _rule(
        "R63",
        "03 v2.1 §9 строка 15",
        states=PRE_PLANNING_STATES,
        qualifier=BEFORE_PLANNING,
        triggers=("RELEVANCE_LOST",),
        guards=all_of("G27_PRE_EXPERIMENT_DISMISSIBLE"),
        guard_text="`G27_PRE_EXPERIMENT_DISMISSIBLE`",
        kind=OutcomeKind.ADMINISTRATIVE_DISPOSITION,
        records=_ADMIN_RECORD,
        confirmation="Да, если зависит от решения Кирилла",
        command="DismissPreExperiment",
        notes=(
            "Административная обработка завершена с disposition `PRE_EXPERIMENT_DISMISSED`;"
            " новое состояние/статус не создаются"
        ),
    ),
    _rule(
        "R64",
        "03 v2.3 §9 строка 16",
        states=NON_TERMINAL_STATES,
        excluded_states=frozenset({"PAUSED_USER"}),
        qualifier=AFTER_PLANNING,
        triggers=("RELEVANCE_LOST",),
        guard_text="Потеря подтверждена; целевое состояние вычислено routing policy §9.1",
        targets=("EVIDENCE_COLLECTION", "EXPERIMENT_CLOSURE"),
        routing=UNRECORDED_DATA,
        records=(
            "Основание, дата, действия, данные, обязательства; вычисленная цель, значение"
            " предиката и прочитанные авторитетные записи"
        ),
        confirmation="Да, если зависит от решения Кирилла",
        command="RecordRelevanceOutcome",
        notes=(
            "`PAUSED_USER` исключён текстом самой строки `03 v2.3` §9 16 (`PLS-085`): этот"
            " вход разрешается строкой §9 7 (R55), которая той же версией приведена к"
            " multi-target и несёт ту же routing policy §9.1. Исходы перестали расходиться"
            " — обе строки маршрутизируют одним предикатом"
        ),
    ),
)


#: `03 v2.1` §10.1 — подготовка, 6 правил.
_SECTION_10_1: tuple[Rule, ...] = (
    _rule(
        "R65",
        "03 v2.1 §10.1 строка 1",
        states=PREPARATION_STATES,
        qualifier=BEFORE_FIRST_USER_ACCEPTANCE,
        triggers=("PREPARATION_BUDGET_CHECK",),
        guard_text="Учтено 45 минут активной подготовки",
        kind=OutcomeKind.SELF_TRANSITION,
        records=(
            "Вероятность завершения, выбранная глубина, удалённые улучшения, предлагаемое"
            " сужение scope"
        ),
        confirmation="Нет на проверку; да на изменение scope",
        command="FireTimer",
        notes="«Любое подготовительное состояние до первого `USER_ACCEPTANCE`»",
    ),
    _rule(
        "R66",
        "03 v2.1 §10.1 строка 2",
        states=PREPARATION_STATES,
        qualifier=BEFORE_FIRST_USER_ACCEPTANCE,
        triggers=("PREPARATION_LIMIT_REACHED",),
        guard_text="Учтено 60 минут подготовки",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Время, лучший вариант, пробелы, влияние и варианты",
        confirmation="Нет на остановку; да на дополнительное время",
        command="FireTimer",
        notes="«То же состояние; подготовка приостановлена»",
    ),
    _rule(
        "R67",
        "03 v2.1 §10.1 строка 3",
        states=PREPARATION_STATES,
        qualifier=PREPARATION_SUSPENDED,
        triggers=("ADDITIONAL_TIME_APPROVED",),
        guard_text="Кирилл указал конкретный дополнительный объём времени",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Объём, назначение и новый контрольный момент",
        confirmation="Да",
        command="GrantAdditionalTime",
    ),
    _rule(
        "R68",
        "03 v2.1 §10.1 строка 4",
        states=PREPARATION_STATES,
        qualifier=PREPARATION_SUSPENDED,
        triggers=("TR_SCOPE_NARROWED_OR_DATA_ADDED",),
        guard_text="Определена материальность",
        targets=("REWORK_REQUIRED", "REVALIDATION_REQUIRED"),
        routing=MATERIALITY,
        records="Решение, данные, материальность и маршрут",
        confirmation="Да",
        command="NarrowScopeOrAddData",
    ),
    _rule(
        "R69",
        "03 v2.1 §10.1 строка 5",
        states=PREPARATION_STATES,
        qualifier=SUSPENDED_BEFORE_PLANNING,
        triggers=("PRE_EXPERIMENT_DISMISSED",),
        guards=all_of("G27_PRE_EXPERIMENT_DISMISSIBLE"),
        guard_text="`G27_PRE_EXPERIMENT_DISMISSIBLE`",
        kind=OutcomeKind.ADMINISTRATIVE_DISPOSITION,
        records=_ADMIN_RECORD,
        confirmation="Да",
        command="DismissPreExperiment",
        notes="`PRE_EXPERIMENT_DISMISSED` по явному прекращению Кирилла",
    ),
    _rule(
        "R70",
        "03 v2.1 §10.1 строка 6",
        states=PREPARATION_STATES,
        qualifier=SUSPENDED_AFTER_PLANNING,
        triggers=("TR_USER_CLOSES_CASE",),
        guard_text="Решение явно зафиксировано",
        targets=("EXPERIMENT_CLOSURE",),
        records="Причина, время и отсутствие/наличие действия",
        confirmation="Да",
        command="CloseCaseByUser",
    ),
)


#: `03 v2.1` §10.2 — нагрузка и расходы, 4 правила.
_SECTION_10_2: tuple[Rule, ...] = (
    _rule(
        "R71",
        "03 v2.1 §10.2 строка 1",
        states={"EXECUTION"},
        triggers=("USER_LOAD_LIMIT_REACHED",),
        guard_text="Учтено 5 часов внешних действий за неделю",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Нагрузка, остаток плана, польза и варианты",
        confirmation="Нет на остановку",
        command="RecordWorkloadOutcome",
        notes="«`EXECUTION`; новые действия приостановлены»",
    ),
    _rule(
        "R72",
        "03 v2.1 §10.2 строка 2",
        states={"EXECUTION"},
        qualifier=WORKLOAD_SUSPENDED,
        triggers=("TR_WORKLOAD_LIMIT_NOT_EXTENDED",),
        guard_text="Без превышения план не продолжается",
        targets=("EVIDENCE_COLLECTION",),
        records="Решение, выполненные/пропущенные действия и влияние на сигнал",
        confirmation="Да",
        command="RecordWorkloadOutcome",
    ),
    _rule(
        "R73",
        "03 v2.1 §10.2 строка 3",
        states={"EXECUTION"},
        qualifier=WORKLOAD_SUSPENDED,
        triggers=("TR_WORKLOAD_EXCESS_APPROVED",),
        guard_text="Дополнительная нагрузка конкретна; изменение материально",
        targets=("REVALIDATION_REQUIRED",),
        records="Объём, основание, риск и подтверждение",
        confirmation="Да; затем три гейта",
        command="RecordWorkloadOutcome",
    ),
    _rule(
        "R74",
        "03 v2.1 §10.2 строка 4",
        states={"EXECUTION"},
        qualifier=EXPENSE_NOT_AUTHORIZED,
        triggers=("UNAPPROVED_EXPENSE_DETECTED",),
        guard_text="`G10_EXPENSE_AUTHORIZED` не выполнен",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Сумма, назначение, отсутствие подтверждения и отмена",
        confirmation="Нет на блокировку; да до возможного расхода",
        command="BlockUnapprovedExpense",
        notes=(
            "«`EXECUTION`; расход и связанное действие блокированы». Отрицательный"
            " вердикт `G10_EXPENSE_AUTHORIZED` — условие применения правила, а не его"
            " guard: имя триггера `UNAPPROVED_EXPENSE_DETECTED` отсутствие разрешения"
            " утверждает, но не доказывает, поэтому оно читается из записей полномочий"
        ),
    ),
)


#: `03 v2.1` §10.3 — необратимый предел, 2 правила.
_SECTION_10_3: tuple[Rule, ...] = (
    _rule(
        "R75",
        "03 v2.1 §10.3 строка 1",
        states=NON_TERMINAL_STATES - CLOSING_STATES,
        qualifier=AFTER_FIRST_START,
        triggers=("DAY_14_REACHED",),
        guard_text="Наступил абсолютный deadline от неизменяемого `experiment_started_at`",
        targets=("EVIDENCE_COLLECTION",),
        records=(
            "Старт и deadline, запрет новых действий, доступные/ожидаемые данные и обязательства"
        ),
        confirmation="Нет на остановку",
        command="FireTimer",
        notes="«Любое нетерминальное состояние начатого эксперимента, кроме закрывающих»",
    ),
    _rule(
        "R76",
        "03 v2.1 §10.3 строка 2",
        states=CLOSING_STATES,
        triggers=("DAY_14_REACHED",),
        guard_text="Наступил абсолютный deadline",
        kind=OutcomeKind.SELF_TRANSITION,
        records="Дата, данные, недостающий сигнал, обязательства и маршрут завершения",
        confirmation="Нет",
        command="FireTimer",
        notes="«Текущее закрывающее состояние сохраняется; новые внешние действия запрещены»",
    ),
)


#: `03 v2.1` §16.1 — поздний внешний ответ, 2 правила.
_SECTION_16_1: tuple[Rule, ...] = (
    _rule(
        "R77",
        "03 v2.1 §16.1 строка 1",
        states=TERMINAL_STATES,
        triggers=("LATE_EXTERNAL_RESPONSE_RECEIVED",),
        guards=all_of("G26_LATE_EVIDENCE_ONLY"),
        guard_text="`G26_LATE_EVIDENCE_ONLY`",
        kind=OutcomeKind.TERMINAL_ANNOTATION,
        records="Новая версия late evidence, источник, дата, связь с кейсом; запрет пересчёта",
        confirmation="Нет для регистрации",
        command="RegisterLateEvidence",
        notes="«То же терминальное состояние»: ни статуса, ни пересчёта зачёта (`PLS-038`)",
    ),
    _rule(
        "R78",
        "03 v2.1 §16.1 строка 2",
        states=TERMINAL_STATES,
        triggers=("TR_LATE_RESPONSE_REQUIRES_NEW_CASE",),
        guard_text="Ответ зарегистрирован как late evidence; старый статус неизменен",
        kind=OutcomeKind.LINKED_CASE_CREATION,
        records="Late evidence, ссылка между кейсами, новый вопрос и новый baseline",
        confirmation="Да для запуска нового кейса",
        command="CreateLinkedCase",
        creates_case=True,
        notes=(
            "Старый кейс не изменяется; новый связанный кейс создаётся отдельно через"
            " `CASE_SUBMITTED` (`PLS-053`)"
        ),
    ),
)

_SECTIONS: dict[str, tuple[Rule, ...]] = {
    "03 §7": _SECTION_7,
    "03 §8": _SECTION_8,
    "03 §9": _SECTION_9,
    "03 §10.1": _SECTION_10_1,
    "03 §10.2": _SECTION_10_2,
    "03 §10.3": _SECTION_10_3,
    "03 §16.1": _SECTION_16_1,
}

#: Every parsed row, including the one withdrawn from execution. Kept so a
#: withdrawn identifier stays visible and is never reused for a new rule.
ALL_RULES: tuple[Rule, ...] = tuple(rule for section in _SECTIONS.values() for rule in section)

#: The rules the resolver may return: 77 after the withdrawal of R32.
RULE_CATALOG: tuple[Rule, ...] = tuple(rule for rule in ALL_RULES if not rule.withdrawn)

WITHDRAWN_RULES: tuple[Rule, ...] = tuple(rule for rule in ALL_RULES if rule.withdrawn)

RULES_BY_ID: dict[str, Rule] = {rule.id: rule for rule in ALL_RULES}

#: Active rule counts per source table. `03 §8` holds 20 of its 21 parsed rows:
#: строка 5 (R32) is withdrawn as a duplicate of §7 строк 3, 5 и 7.
SECTION_COUNTS: dict[str, int] = {
    name: sum(1 for rule in section if not rule.withdrawn) for name, section in _SECTIONS.items()
}

#: Which active rules each trigger can start. Built from the catalogue rather
#: than restated next to the registry, so the two cannot drift apart.
TRIGGER_RULE_INDEX: dict[str, tuple[str, ...]] = {}
for _rule_entry in RULE_CATALOG:
    for _trigger_id in _rule_entry.triggers:
        TRIGGER_RULE_INDEX[_trigger_id] = TRIGGER_RULE_INDEX.get(_trigger_id, ()) + (
            _rule_entry.id,
        )


def rules_for_state(state: str) -> tuple[Rule, ...]:
    """Every active rule whose source states admit `state`, exclusions applied."""
    return tuple(
        rule
        for rule in RULE_CATALOG
        if state in rule.source_states and state not in rule.excluded_states
    )

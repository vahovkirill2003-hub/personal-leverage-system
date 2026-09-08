"""TriggerRegistry — the closed input type of the state machine (`17 v0.3` §1.4).

`execute_trigger` accepts an identifier from this registry and nothing else: an
unknown identifier is refused before any state is read, so an unrecognised input
can never reach a guard, a lock, or a write.

The registry is derived from `03 v2.1` §4 and adds no product event. It holds
64 identifiers:

    52 events of the `03 v2.1` §4 catalogue
   − 5 journal-only events, which start no rule (`03 v2.1` §4)
   − 1 companion event, which is written with a rule but starts none
   + 1 for splitting `DECISION_DEFERRED` by the side that is waited on
   + 17 technical identifiers for rules whose `03` "Событие" column is prose
   = 64

Two classes of `03` §4 event are deliberately *not* inputs of `execute_trigger`,
and both are listed here so the exclusion is checkable rather than implied by
absence:

**Journal-only** (5) — recorded in the ledger as observed facts; their
consequences arrive through other rules (`03 v2.1` §4).

**Companion** (1) — `EXPERIMENT_STARTED`. `03 v2.1` §7 строка 13 and §10.3 write
it together with `USER_ACCEPTED`, atomically, as the act that fixes
`experiment_started_at`. It starts no rule of its own: R13 is started by
`USER_ACCEPTED`. Admitting it as an input would offer a second way to reach the
same rule and, worse, a way to claim a start without the acceptance that
justifies it.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The one `03 v2.1` §4 event written together with a rule's transition rather
#: than starting one: it is an output of R13, never an input.
COMPANION_EVENTS = ("EXPERIMENT_STARTED",)

#: The five `03 v2.1` §4 events that start no rule.
JOURNAL_ONLY_EVENTS = (
    "EXTERNAL_ACTION_REQUESTED",
    "PACKAGE_BOUNDARY_REACHED",
    "NON_MATERIAL_CHANGE_RECORDED",
    "RELEVANCE_CONFIRMED",
    "LATE_EVIDENCE_RECORDED",
)

#: Full `03 v2.1` §4 event catalogue, in the order of its table.
PRODUCT_EVENTS = (
    # Подготовка
    "CASE_SUBMITTED",
    "INTAKE_ACCEPTED",
    "CLARIFICATION_COMPLETED",
    "MAP_COMPLETED",
    "PLAN_COMPLETED",
    "DOSSIER_READY",
    "PREPARATION_BUDGET_CHECK",
    "PREPARATION_LIMIT_REACHED",
    "ADDITIONAL_TIME_APPROVED",
    # Административное прекращение до Planning
    "PRE_EXPERIMENT_DISMISSED",
    # Гейты
    "TECH_REVIEW_PASSED",
    "TECH_REVIEW_RETURNED",
    "THIRD_MANDATORY_DEFECT",
    "REVIEWER_RECLASSIFIED_GAP",
    "SYSTEM_ACCEPTED",
    "SYSTEM_ACCEPTED_WITH_GAPS",
    "SYSTEM_RETURNED",
    # Решения Кирилла
    "USER_ACCEPTED",
    "USER_RETURNED",
    "USER_DEFERRED",
    "USER_REJECTED",
    "LAUNCH_WITHDRAWN",
    "RESUMPTION_CONFIRMED",
    "DECISION_RECORDED",
    "DECISION_DEFERRED",
    # Старт эксперимента
    "EXPERIMENT_STARTED",
    # Исполнение
    "EXTERNAL_ACTION_REQUESTED",
    "EXTERNAL_ACTION_COMPLETED",
    "PLANNED_ACTION_SKIPPED",
    "EXPENSE_REQUESTED",
    "PACKAGE_BOUNDARY_REACHED",
    # Условия
    "SUCCESS_TRIGGERED",
    "REVIEW_TRIGGERED",
    "STOP_TRIGGERED",
    "EXPERIMENT_DEADLINE_REACHED",
    "DAY_14_REACHED",
    # Доказательства и закрытие
    "EVIDENCE_READY",
    "CLOSURE_COMPLETED",
    "LATE_EXTERNAL_RESPONSE_RECEIVED",
    "LATE_EVIDENCE_RECORDED",
    # Ожидание
    "USER_WAIT_24H",
    "USER_WAIT_72H",
    "EXTERNAL_WAIT_STARTED",
    "EXTERNAL_RESPONSE_RECEIVED",
    "EXTERNAL_CONTROL_DEADLINE_REACHED",
    "DEFERRED_DECISION_DEADLINE_REACHED",
    # Изменения
    "MATERIAL_CHANGE_DETECTED",
    "NON_MATERIAL_CHANGE_RECORDED",
    "RELEVANCE_LOST",
    "RELEVANCE_CONFIRMED",
    # Лимиты
    "USER_LOAD_LIMIT_REACHED",
    "UNAPPROVED_EXPENSE_DETECTED",
)


@dataclass(frozen=True)
class Trigger:
    """One member of the closed input type.

    `product_event` names the `03 v2.1` §4 event this identifier maps onto. The
    two `DECISION_DEFERRED_BY_*` identifiers share one product event: the split
    is technical, made so the resolver can tell the two `03` §9 rows apart by
    identifier instead of by guessing the waiting side.

    `kind` records where the identifier comes from — "product" for an event of
    the §4 catalogue, "product_split" for the two halves of `DECISION_DEFERRED`,
    "technical" for a rule whose `03` "Событие" column is prose.

    Which rules a trigger can start is not restated here: it is derived from the
    catalogue as `rules.TRIGGER_RULE_INDEX`, so the registry and the catalogue
    cannot drift apart.
    """

    id: str
    product_event: str
    kind: str
    note: str = ""


def _product(identifier: str) -> Trigger:
    return Trigger(id=identifier, product_event=identifier, kind="product")


def _split(identifier: str, event: str) -> Trigger:
    return Trigger(
        id=identifier,
        product_event=event,
        kind="product_split",
        note="`03 v2.1` §9 splits DECISION_DEFERRED by the side that is waited on",
    )


def _technical(identifier: str, prose: str) -> Trigger:
    return Trigger(id=identifier, product_event="", kind="technical", note=prose)


#: The 17 technical identifiers for rules whose `03` "Событие" column is prose
#: (`17 v0.3` §1.4 table). Each starts exactly one rule of the catalogue.
_TECHNICAL: tuple[Trigger, ...] = (
    _technical("TR_ACTION_WITHIN_PACKAGE", "Действие внутри бесплатного пакета"),
    _technical(
        "TR_ACTION_OUTSIDE_PACKAGE_AUTHORIZED",
        "Действие вне пакета, но без материального изменения",
    ),
    _technical("TR_REWORK_ROUTED", "Дефект маршрутизирован"),
    _technical("TR_REVALIDATION_ROUTED", "Изменение маршрутизировано"),
    _technical(
        "TR_ESCALATION_RESOLUTION_CHOSEN", "Кирилл выбирает исправление/сужение/данные/ресурс"
    ),
    _technical("TR_ESCALATION_CLOSURE_CHOSEN", "Кирилл выбирает Closure"),
    _technical("TR_REVIEW_CONTINUE_UNCHANGED", "Продолжить без материального изменения"),
    _technical("TR_REVIEW_REPLAN_MATERIAL", "Материально перепланировать"),
    _technical("TR_REVIEW_CLOSE_STOP_OR_INCONCLUSIVE", "Закрыть stop/inconclusive"),
    _technical(
        "TR_UNRECORDED_EVIDENCE_FOUND", "Найдено незарегистрированное доступное свидетельство"
    ),
    _technical("TR_USER_RESPONSE_RECEIVED", "Ответ получен"),
    _technical("TR_DEFERRED_CONDITION_MET", "Условие наступило"),
    _technical("TR_SCOPE_NARROWED_OR_DATA_ADDED", "Scope сужен или получены новые данные"),
    _technical("TR_USER_CLOSES_CASE", "Кирилл закрывает кейс"),
    _technical("TR_WORKLOAD_LIMIT_NOT_EXTENDED", "Кирилл не расширяет лимит"),
    _technical("TR_WORKLOAD_EXCESS_APPROVED", "Кирилл одобряет превышение"),
    _technical(
        "TR_LATE_RESPONSE_REQUIRES_NEW_CASE", "Поздний ответ требует нового решения или действия"
    ),
)

_PRODUCT_TRIGGERS: tuple[Trigger, ...] = tuple(
    _product(event)
    for event in PRODUCT_EVENTS
    if event not in JOURNAL_ONLY_EVENTS
    and event not in COMPANION_EVENTS
    and event != "DECISION_DEFERRED"
) + (
    _split("DECISION_DEFERRED_BY_USER", "DECISION_DEFERRED"),
    _split("DECISION_DEFERRED_BY_EXTERNAL", "DECISION_DEFERRED"),
)

TRIGGERS: dict[str, Trigger] = {t.id: t for t in _PRODUCT_TRIGGERS + _TECHNICAL}


class UnknownTrigger(ValueError):
    """The identifier is not a member of the closed type (`17 v0.3` §1.4).

    Raised before any state is read: an input outside the registry is not a
    failed command against a case, it is not a command at all.
    """


def trigger(identifier: str) -> Trigger:
    """Return the registry entry, or refuse the identifier."""
    try:
        return TRIGGERS[identifier]
    except KeyError:
        raise UnknownTrigger(
            f"{identifier!r} is not one of the {len(TRIGGERS)} triggers of `17` §1.4"
        ) from None

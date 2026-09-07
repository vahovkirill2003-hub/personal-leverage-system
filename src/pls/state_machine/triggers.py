"""TriggerRegistry — the closed input type of the state machine (`17 v0.3` §1.4).

`execute_trigger` accepts an identifier from this registry and nothing else: an
unknown identifier is refused before any state is read, so an unrecognised input
can never reach a guard, a lock, or a write.

The registry is derived from `03 v2.1` §4 and adds no product event. It holds
65 identifiers:

    52 events of the `03 v2.1` §4 catalogue
   − 5 journal-only events, which start no rule (`03 v2.1` §4)
   + 1 for splitting `DECISION_DEFERRED` by the side that is waited on
   + 17 technical identifiers for rules whose `03` "Событие" column is prose
   = 65

The five journal-only events are recorded in the ledger as observed facts and
are deliberately *not* inputs of `execute_trigger`; their consequences arrive
through other rules. They are listed here so that the exclusion is checkable
rather than implied by absence.
"""

from __future__ import annotations

from dataclasses import dataclass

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
    """

    id: str
    product_event: str
    kind: str
    rule_ids: tuple[str, ...]
    note: str = ""


def _product(identifier: str, *rule_ids: str) -> Trigger:
    return Trigger(id=identifier, product_event=identifier, kind="product", rule_ids=rule_ids)


def _split(identifier: str, event: str, *rule_ids: str) -> Trigger:
    return Trigger(
        id=identifier,
        product_event=event,
        kind="product_split",
        rule_ids=rule_ids,
        note="`03 v2.1` §9 splits DECISION_DEFERRED by the side that is waited on",
    )


def _technical(identifier: str, event: str, rule_id: str, prose: str) -> Trigger:
    return Trigger(
        id=identifier, product_event=event, kind="technical", rule_ids=(rule_id,), note=prose
    )


#: The 17 technical identifiers for rules whose `03` "Событие" column is prose
#: (`17 v0.3` §1.4 table). Each is bound to exactly one rule.
_TECHNICAL: tuple[Trigger, ...] = (
    _technical("TR_ACTION_WITHIN_PACKAGE", "", "R28", "Действие внутри бесплатного пакета"),
    _technical(
        "TR_ACTION_OUTSIDE_PACKAGE_AUTHORIZED",
        "",
        "R29",
        "Действие вне пакета, но без материального изменения",
    ),
    _technical("TR_REWORK_ROUTED", "", "R38", "Дефект маршрутизирован"),
    _technical("TR_REVALIDATION_ROUTED", "", "R40", "Изменение маршрутизировано"),
    _technical(
        "TR_ESCALATION_RESOLUTION_CHOSEN",
        "",
        "R41",
        "Кирилл выбирает исправление/сужение/данные/ресурс",
    ),
    _technical("TR_ESCALATION_CLOSURE_CHOSEN", "", "R43", "Кирилл выбирает Closure"),
    _technical("TR_REVIEW_CONTINUE_UNCHANGED", "", "R44", "Продолжить без материального изменения"),
    _technical("TR_REVIEW_REPLAN_MATERIAL", "", "R46", "Материально перепланировать"),
    _technical("TR_REVIEW_CLOSE_STOP_OR_INCONCLUSIVE", "", "R47", "Закрыть stop/inconclusive"),
    _technical(
        "TR_UNRECORDED_EVIDENCE_FOUND",
        "",
        "R48",
        "Найдено незарегистрированное доступное свидетельство",
    ),
    _technical("TR_USER_RESPONSE_RECEIVED", "", "R52", "Ответ получен"),
    _technical("TR_DEFERRED_CONDITION_MET", "", "R61", "Условие наступило"),
    _technical(
        "TR_SCOPE_NARROWED_OR_DATA_ADDED", "", "R68", "Scope сужен или получены новые данные"
    ),
    _technical("TR_USER_CLOSES_CASE", "", "R70", "Кирилл закрывает кейс"),
    _technical("TR_WORKLOAD_LIMIT_NOT_EXTENDED", "", "R72", "Кирилл не расширяет лимит"),
    _technical("TR_WORKLOAD_EXCESS_APPROVED", "", "R73", "Кирилл одобряет превышение"),
    _technical(
        "TR_LATE_RESPONSE_REQUIRES_NEW_CASE",
        "",
        "R78",
        "Поздний ответ требует нового решения или действия",
    ),
)

_PRODUCT_TRIGGERS: tuple[Trigger, ...] = tuple(
    _product(event)
    for event in PRODUCT_EVENTS
    if event not in JOURNAL_ONLY_EVENTS and event != "DECISION_DEFERRED"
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
            f"{identifier!r} is not one of the {len(TRIGGERS)} triggers of `17 v0.3` §1.4"
        ) from None

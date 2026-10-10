"""TB-06 (first part): RuleCatalog, TriggerRegistry and the resolver.

T01 partial per `PLS-069`–`PLS-072`: the catalogue parses all 78 rows of the
`03 v2.1` tables, executes the 77 that remain after the withdrawal of the
duplicate R32, adds nothing `03 v2.1` does not contain, and reaches every rule
through exactly one command of the `17` §1.2 registry. T20 partial: the twelve
forbidden rows of `03` §11 have no route through the resolver.

The catalogue's counts are checked against `17 v0.3` §1.3 and its command
coverage against §1.5 — both transcribed here from the specification, so a test
passes because the catalogue agrees with the accepted text and not because both
were generated from the same source.

No fixture carries personal data: the only inputs here are state names, trigger
identifiers and boolean context (`22` §0.3).
"""

from __future__ import annotations

import re
from dataclasses import replace
from itertools import product
from unittest.mock import patch

import pytest

from pls.state_machine import ACTIVE_STATES, STATES, resolver
from pls.state_machine.context import ALWAYS, USER_ACCEPTANCE_MODES, ResolutionContext
from pls.state_machine.resolver import (
    AmbiguousRule,
    NoRuleApplies,
    UnroutableTarget,
    candidates,
    resolve,
)
from pls.state_machine.rules import (
    ALL_RULES,
    RULE_CATALOG,
    RULES_BY_ID,
    SECTION_COUNTS,
    TRIGGER_RULE_INDEX,
    WITHDRAWN_RULES,
    OutcomeKind,
)
from pls.state_machine.triggers import (
    COMPANION_EVENTS,
    JOURNAL_ONLY_EVENTS,
    PRODUCT_EVENTS,
    TRIGGERS,
    UnknownTrigger,
)

# `17 v0.3` §1.3, таблица «Источник в 03 → Правил», с поправкой решения Кирилла
# от 7 сентября 2026: §8 строка 5 (R32) выведена из активного каталога как
# дублирующая, поэтому активных правил 77, а не 78.
SPEC_SECTION_COUNTS = {
    "03 §7": 27,
    "03 §8": 20,
    "03 §9": 16,
    "03 §10.1": 6,
    "03 §10.2": 4,
    "03 §10.3": 2,
    "03 §16.1": 2,
}

# `17 v0.3` §1.3, таблица outcome kinds.
SPEC_OUTCOME_COUNTS = {
    OutcomeKind.STATE_TRANSITION: 59,
    OutcomeKind.SELF_TRANSITION: 10,
    OutcomeKind.ADMINISTRATIVE_DISPOSITION: 6,
    OutcomeKind.TERMINAL_ANNOTATION: 1,
    OutcomeKind.LINKED_CASE_CREATION: 1,
}

# `17 v0.3` §1.5, таблица «Команда → Правила», с исключением R32: 77/77.
SPEC_COMMAND_COVERAGE = {
    "SubmitOpportunity": ["R01"],
    "CompleteStage": ["R02", "R04", "R06", "R08"],
    "DismissPreExperiment": ["R03", "R05", "R07", "R54", "R63", "R69"],
    "PublishRevision": ["R09"],
    "CommitGateRecord": ["R10", "R11", "R12", "R34", "R35", "R36"],
    "ConsumeDecisionIntent": ["R13", "R14", "R15", "R16", "R17", "R37", "R45", "R51"],
    "RecordExternalAction": ["R18", "R28", "R29"],
    "RecordConditionOutcome": ["R19", "R21", "R22", "R23", "R33", "R44", "R46", "R47"],
    "RecordEvidence": ["R20", "R48"],
    "FireTimer": ["R24", "R49", "R50", "R58", "R62", "R65", "R66", "R75", "R76"],
    "CompleteClosure": ["R25"],
    "CommitDecisionUpdate": ["R26", "R27", "R59", "R60"],
    "RequestExpense": ["R30"],
    "SkipPlannedAction": ["R31"],
    "RouteRework": ["R38"],
    "DetectMaterialChange": ["R39", "R53"],
    "RouteRevalidation": ["R40"],
    "ResolveEscalation": ["R41", "R43"],
    "ReclassifyDefect": ["R42"],
    "ResumeFromPause": ["R52", "R61"],
    "RecordRelevanceOutcome": ["R55", "R64"],
    "StartExternalWait": ["R56"],
    "RecordExternalResponse": ["R57"],
    "GrantAdditionalTime": ["R67"],
    "NarrowScopeOrAddData": ["R68"],
    "CloseCaseByUser": ["R70"],
    "RecordWorkloadOutcome": ["R71", "R72", "R73"],
    "BlockUnapprovedExpense": ["R74"],
    "RegisterLateEvidence": ["R77"],
    "CreateLinkedCase": ["R78"],
}


def _contexts() -> list[ResolutionContext]:
    """Every combination of the authoritative flags a qualifier can read.

    Exhaustive rather than sampled: determinism is a claim about all reachable
    contexts, and 2**8 × 3 combinations are cheap enough to check them all.
    """
    out = []
    for flags in product([False, True], repeat=11):
        (
            planning,
            accepted,
            started,
            action,
            prep,
            load,
            deferred,
            counted,
            unrecorded,
            expense,
            authorized,
        ) = flags
        for return_state in (None, "INTAKE", "EXECUTION"):
            for mode in (None, *sorted(USER_ACCEPTANCE_MODES)):
                out.append(
                    ResolutionContext(
                        planning_entered=planning,
                        first_user_acceptance_entered=accepted,
                        experiment_started=started,
                        countable_external_action=action,
                        preparation_suspended=prep,
                        workload_suspended=load,
                        deferred_decision_pending=deferred,
                        counted=counted,
                        unrecorded_available_data=unrecorded,
                        expense_involved=expense,
                        expense_authorized=authorized,
                        user_acceptance_mode=mode,
                        return_state=return_state,
                    )
                )
    return out


CONTEXTS = _contexts()


def _keys() -> list[tuple[str, str]]:
    return [(state, trigger_id) for state in sorted(STATES) for trigger_id in sorted(TRIGGERS)]


# --- RuleCatalog: `17 v0.3` §1.3 -------------------------------------------


def test_the_catalogue_holds_77_active_rules_of_78_parsed_rows() -> None:
    """Кирилл, 7 сентября 2026: R32 is a duplicate row, not a separate rule."""
    assert len(ALL_RULES) == 78
    assert [rule.id for rule in ALL_RULES] == [f"R{n:02d}" for n in range(1, 79)]
    assert len(RULE_CATALOG) == 77
    assert [rule.id for rule in WITHDRAWN_RULES] == ["R32"]


def test_the_withdrawn_identifier_is_kept_and_not_reused() -> None:
    """The number is not recycled and the row stays readable with its reason."""
    withdrawn = RULES_BY_ID["R32"]
    assert withdrawn.withdrawn
    assert withdrawn not in RULE_CATALOG
    assert [rule.id for rule in RULE_CATALOG].count("R32") == 0
    assert len({rule.id for rule in ALL_RULES}) == 78


def test_the_dismissal_of_a_pre_planning_entry_now_resolves() -> None:
    """R03/R05/R07 while preparation runs, R69 once it is suspended."""
    active = ResolutionContext(preparation_suspended=False)
    suspended = ResolutionContext(preparation_suspended=True)
    for state, rule_id in (
        ("INTAKE", "R03"),
        ("CLARIFICATION", "R05"),
        ("FACT_UNKNOWN_MAPPING", "R07"),
    ):
        assert resolve(state, "PRE_EXPERIMENT_DISMISSED", active).rule.id == rule_id
        assert resolve(state, "PRE_EXPERIMENT_DISMISSED", suspended).rule.id == "R69"
    assert RULES_BY_ID["R69"].confirmation == "Да"


def test_each_source_table_contributes_the_rules_17_counts() -> None:
    assert SECTION_COUNTS == SPEC_SECTION_COUNTS
    assert sum(SPEC_SECTION_COUNTS.values()) == 77


def test_every_rule_has_exactly_one_outcome_kind_in_the_stated_proportions() -> None:
    counted = {kind: 0 for kind in OutcomeKind}
    for rule in RULE_CATALOG:
        counted[rule.outcome_kind] += 1
    assert counted == SPEC_OUTCOME_COUNTS


def test_every_rule_names_its_row_in_03() -> None:
    """A catalogue entry that cannot be traced to a row is a rule of its own."""
    # A row cites the baseline version that last changed it, so the catalogue
    # carries two versions at once: `03 v2.3` for the four rows `PLS-085`
    # rewrote, `03 v2.1` for every row untouched since. Both are traceable; a
    # citation of neither would be a rule of the catalogue's own making.
    changed_by_pls_085 = {"R39", "R53", "R55", "R64"}
    for rule in RULE_CATALOG:
        expected = "03 v2.3 §" if rule.id in changed_by_pls_085 else "03 v2.1 §"
        assert rule.source.startswith(expected), f"{rule.id}: {rule.source}"
        assert rule.required_records, f"{rule.id} has no required records"
        assert rule.confirmation, f"{rule.id} has no confirmation column"


def test_no_rule_leaves_or_enters_a_state_outside_03() -> None:
    for rule in RULE_CATALOG:
        assert rule.source_states <= STATES
        assert set(rule.targets) <= STATES


def test_only_the_genesis_rule_has_no_source_state() -> None:
    """`17 v0.3` §3.7: a case is created by one rule and no other."""
    without_source = [rule for rule in RULE_CATALOG if not rule.source_states]
    assert [rule.id for rule in without_source] == ["R01"]
    assert without_source[0].creates_case is True


def test_command_coverage_is_77_of_77() -> None:
    """`17` §1.5: exactly one command path per rule, no rule left over.

    77 after the withdrawal of R32; `DismissPreExperiment` keeps six rules, and
    no other row of the §1.5 table changes.
    """
    actual: dict[str, list[str]] = {}
    for rule in RULE_CATALOG:
        actual.setdefault(rule.command, []).append(rule.id)
    assert {k: sorted(v) for k, v in actual.items()} == {
        k: sorted(v) for k, v in SPEC_COMMAND_COVERAGE.items()
    }
    assert sum(len(v) for v in SPEC_COMMAND_COVERAGE.values()) == 77


def test_multi_target_rules_carry_a_routing_predicate() -> None:
    """`03 v2.1` §9.1: several admissible targets, one computed choice."""
    multi = [rule for rule in RULE_CATALOG if rule.multi_target]
    # `R55` joined them with `PLS-085`: `03 v2.3` §9 строка 7 no longer closes
    # the case directly, it routes by the same §9.1 predicate as `R64`.
    assert {rule.id for rule in multi} == {"R38", "R40", "R52", "R55", "R64", "R68"}
    for rule in multi:
        assert rule.routing is not None
        assert rule.routing.predicate_phrase


def test_the_routing_predicate_of_r64_follows_pls_068() -> None:
    """`03 v2.1` §9.1: unrecorded available data → Evidence, otherwise Closure."""
    rule = RULES_BY_ID["R64"]
    with_data = ResolutionContext(planning_entered=True, unrecorded_available_data=True)
    without = ResolutionContext(planning_entered=True, unrecorded_available_data=False)
    assert rule.target_for(with_data) == "EVIDENCE_COLLECTION"
    assert rule.target_for(without) == "EXPERIMENT_CLOSURE"


# --- Guards as an executable requirement: `17 v0.3` §1.3, §2 --------------


def test_a_conditional_guard_is_demanded_only_under_its_condition() -> None:
    """`03 v2.1` §7 строка 13: `G13` "для `REVALIDATED` также"."""
    rule = RULES_BY_ID["R13"]
    initial = ResolutionContext(user_acceptance_mode="INITIAL")
    revalidated = ResolutionContext(user_acceptance_mode="REVALIDATED")

    (initial_set,) = rule.guards.alternatives(initial)
    (revalidated_set,) = rule.guards.alternatives(revalidated)
    assert initial_set == {
        "G07_SYSTEM_ACCEPTED",
        "G08_FULL_USER_ACCEPTED",
        "G28_EXPERIMENT_STARTABLE",
    }
    assert revalidated_set == initial_set | {"G13_REPEAT_GATES_COMPLETE"}
    assert "G13_REPEAT_GATES_COMPLETE" in rule.guard_ids


def test_alternative_bases_are_both_admissible_and_neither_is_a_default() -> None:
    """`03 v2.1` §7 строка 18: `G08` **or** `G12`, plus `G10` only при расходе."""
    rule = RULES_BY_ID["R18"]
    without_expense = ResolutionContext(expense_involved=False)
    with_expense = ResolutionContext(expense_involved=True)

    assert set(rule.guards.alternatives(without_expense)) == {
        frozenset({"G08_FULL_USER_ACCEPTED", "G09_ACTION_AUTHORIZED"}),
        frozenset({"G12_RESUMPTION_ONLY_ACCEPTED", "G09_ACTION_AUTHORIZED"}),
    }
    assert set(rule.guards.alternatives(with_expense)) == {
        frozenset({"G08_FULL_USER_ACCEPTED", "G09_ACTION_AUTHORIZED", "G10_EXPENSE_AUTHORIZED"}),
        frozenset(
            {"G12_RESUMPTION_ONLY_ACCEPTED", "G09_ACTION_AUTHORIZED", "G10_EXPENSE_AUTHORIZED"}
        ),
    }
    # `G09` is demanded whatever basis is taken; neither acceptance guard is.
    assert rule.guards.required(with_expense) == {
        "G09_ACTION_AUTHORIZED",
        "G10_EXPENSE_AUTHORIZED",
    }


#: The three rows where `03` names a guard in order to require its **absence**,
#: with the context that makes that guard hold. Demanding the guard would invert
#: the row, so the negation is carried by the rule's qualifier — and a qualifier
#: only carries it if it actually turns the rule off in that context.
NEGATED_GUARDS = {
    "R17": (
        {"G24_COUNTABLE_EXTERNAL_ACTION"},
        ResolutionContext(planning_entered=True, countable_external_action=True),
    ),
    "R27": ({"G18_COUNTED"}, ResolutionContext(counted=True)),
    "R74": ({"G10_EXPENSE_AUTHORIZED"}, ResolutionContext(expense_authorized=True)),
}


def test_the_guard_text_of_every_rule_agrees_with_its_executable_guards() -> None:
    """`guard_text` documents the `03` column; the expression is the semantics."""
    for rule in RULE_CATALOG:
        mentioned = set(re.findall(r"G\d{2}_[A-Z_]+", rule.guard_text))
        expected = NEGATED_GUARDS.get(rule.id, (set(), None))[0]
        assert mentioned - rule.guard_ids == expected, rule.id
        assert rule.guard_ids <= mentioned, rule.id


def test_every_negated_guard_actually_switches_its_rule_off() -> None:
    """A name is not a condition: the qualifier is exercised, not just read.

    Each of the three rows applies only while the named guard fails. The test
    puts the catalogue in the state where that guard **holds** and requires the
    rule to drop out — which is what distinguishes a real negative condition
    from a rule that merely carries the word "не выполнен" in its prose.
    """
    for rule_id, (guards, holding) in NEGATED_GUARDS.items():
        rule = RULES_BY_ID[rule_id]
        assert rule.qualifier is not ALWAYS, rule_id
        assert rule.qualifier(holding) is False, rule_id
        assert guards & rule.guard_ids == set(), rule_id
        for trigger_id in rule.triggers:
            assert rule.applies(trigger_id, holding) is False, rule_id


def test_an_authorised_expense_leaves_the_blocking_rule_without_a_route() -> None:
    """`03 v2.1` §10.2 строка 4 blocks only what `G10` refused.

    The trigger's name asserts that no authorisation exists; it does not
    establish it. The verdict is read from the authority records, so a claim of
    an unapproved expense against an expense that *was* authorised resolves to
    nothing at all rather than to a block.
    """
    unauthorised = ResolutionContext(expense_involved=True, expense_authorized=False)
    authorised = ResolutionContext(expense_involved=True, expense_authorized=True)

    blocked = resolve("EXECUTION", "UNAPPROVED_EXPENSE_DETECTED", unauthorised)
    assert blocked.rule.id == "R74"
    assert blocked.rule.outcome_kind is OutcomeKind.SELF_TRANSITION

    with pytest.raises(NoRuleApplies):
        resolve("EXECUTION", "UNAPPROVED_EXPENSE_DETECTED", authorised)


# --- TriggerRegistry: `17 v0.3` §1.4 ---------------------------------------


def test_the_registry_is_closed_at_64_identifiers() -> None:
    """52 события §4 − 5 journal-only − 1 companion − 1 расщеплённое, +2, +17."""
    assert len(TRIGGERS) == 64
    kinds = {kind: 0 for kind in ("product", "product_split", "technical")}
    for entry in TRIGGERS.values():
        kinds[entry.kind] += 1
    assert kinds == {"product": 45, "product_split": 2, "technical": 17}
    assert len(PRODUCT_EVENTS) == 52


def test_experiment_started_is_a_companion_event_not_an_input() -> None:
    """`03 v2.1` §7 строка 13: it is written with `USER_ACCEPTED`, not instead of it.

    Admitting it as a trigger would offer a second way into R13 and, worse, a
    way to claim a start without the acceptance that justifies it.
    """
    assert COMPANION_EVENTS == ("EXPERIMENT_STARTED",)
    assert "EXPERIMENT_STARTED" in PRODUCT_EVENTS
    assert "EXPERIMENT_STARTED" not in TRIGGERS
    with pytest.raises(UnknownTrigger):
        resolve("USER_ACCEPTANCE", "EXPERIMENT_STARTED", ResolutionContext())
    assert "EXPERIMENT_STARTED" in RULES_BY_ID["R13"].notes


def test_every_trigger_of_the_registry_starts_at_least_one_active_rule() -> None:
    """The claim §1.4 makes about the registry, checked against the catalogue."""
    unused = sorted(set(TRIGGERS) - set(TRIGGER_RULE_INDEX))
    assert unused == []
    assert set(TRIGGER_RULE_INDEX) <= set(TRIGGERS)


def test_journal_only_events_are_not_inputs_of_the_state_machine() -> None:
    """`03 v2.1` §4: five events are recorded and start no rule."""
    assert len(JOURNAL_ONLY_EVENTS) == 5
    for event in JOURNAL_ONLY_EVENTS:
        assert event in PRODUCT_EVENTS
        assert event not in TRIGGERS
        with pytest.raises(UnknownTrigger):
            candidates("EXECUTION", event, ResolutionContext())


def test_every_rule_trigger_belongs_to_the_registry() -> None:
    for rule in RULE_CATALOG:
        for trigger_id in rule.triggers:
            assert trigger_id in TRIGGERS, f"{rule.id} names an unregistered trigger"


# `17 v0.3` §1.4, таблица технических триггеров: правило → идентификатор.
SPEC_TECHNICAL_TRIGGERS = {
    "R28": "TR_ACTION_WITHIN_PACKAGE",
    "R29": "TR_ACTION_OUTSIDE_PACKAGE_AUTHORIZED",
    "R38": "TR_REWORK_ROUTED",
    "R40": "TR_REVALIDATION_ROUTED",
    "R41": "TR_ESCALATION_RESOLUTION_CHOSEN",
    "R43": "TR_ESCALATION_CLOSURE_CHOSEN",
    "R44": "TR_REVIEW_CONTINUE_UNCHANGED",
    "R46": "TR_REVIEW_REPLAN_MATERIAL",
    "R47": "TR_REVIEW_CLOSE_STOP_OR_INCONCLUSIVE",
    "R48": "TR_UNRECORDED_EVIDENCE_FOUND",
    "R52": "TR_USER_RESPONSE_RECEIVED",
    "R61": "TR_DEFERRED_CONDITION_MET",
    "R68": "TR_SCOPE_NARROWED_OR_DATA_ADDED",
    "R70": "TR_USER_CLOSES_CASE",
    "R72": "TR_WORKLOAD_LIMIT_NOT_EXTENDED",
    "R73": "TR_WORKLOAD_EXCESS_APPROVED",
    "R78": "TR_LATE_RESPONSE_REQUIRES_NEW_CASE",
}


def test_every_technical_trigger_serves_the_rule_17_binds_it_to() -> None:
    technical = {entry.id for entry in TRIGGERS.values() if entry.kind == "technical"}
    assert technical == set(SPEC_TECHNICAL_TRIGGERS.values())
    for rule_id, trigger_id in SPEC_TECHNICAL_TRIGGERS.items():
        assert RULES_BY_ID[rule_id].triggers == (trigger_id,)
        assert TRIGGER_RULE_INDEX[trigger_id] == (rule_id,)


def test_an_unknown_identifier_is_refused_before_any_state_is_read() -> None:
    with pytest.raises(UnknownTrigger):
        resolve("INTAKE", "NOT_A_TRIGGER", ResolutionContext())


def test_the_two_halves_of_decision_deferred_map_to_one_product_event() -> None:
    """`17 v0.3` §1.4: the split is technical; `03` keeps one event."""
    by_user = TRIGGERS["DECISION_DEFERRED_BY_USER"]
    by_external = TRIGGERS["DECISION_DEFERRED_BY_EXTERNAL"]
    assert by_user.product_event == by_external.product_event == "DECISION_DEFERRED"
    assert "DECISION_DEFERRED" not in TRIGGERS


# --- Resolver: `17 v0.3` §1.4 ----------------------------------------------


def test_resolution_returns_one_rule_or_refuses_never_a_default() -> None:
    """Zero and many are both refusals; nothing is chosen by position."""
    context = ResolutionContext()
    with pytest.raises(NoRuleApplies):
        resolve("EXECUTION", "INTAKE_ACCEPTED", context)

    resolution = resolve("INTAKE", "INTAKE_ACCEPTED", context)
    assert resolution.rule.id == "R02"
    assert resolution.target == "CLARIFICATION"


def test_the_genesis_rule_resolves_without_a_source_state() -> None:
    resolution = resolve(None, "CASE_SUBMITTED", ResolutionContext())
    assert resolution.rule.id == "R01"
    assert resolution.target == "INTAKE"


def test_decision_recorded_is_discriminated_by_g18_counted() -> None:
    """`17 v0.3` §1.4, first ambiguous pair: R26/R27 by `G18_COUNTED`."""
    counted = resolve("DECISION_UPDATE", "DECISION_RECORDED", ResolutionContext(counted=True))
    not_counted = resolve("DECISION_UPDATE", "DECISION_RECORDED", ResolutionContext(counted=False))
    assert counted.rule.id == "R26"
    assert counted.target == "CLOSED_COUNTED"
    assert not_counted.rule.id == "R27"
    assert not_counted.target == "CLOSED_NOT_COUNTED"


def test_decision_deferred_is_discriminated_by_the_waiting_side() -> None:
    """`17 v0.3` §1.4, second ambiguous pair: R59/R60 by identifier."""
    by_user = resolve("DECISION_UPDATE", "DECISION_DEFERRED_BY_USER", ResolutionContext())
    by_external = resolve("DECISION_UPDATE", "DECISION_DEFERRED_BY_EXTERNAL", ResolutionContext())
    assert (by_user.rule.id, by_user.target) == ("R59", "PAUSED_USER")
    assert (by_external.rule.id, by_external.target) == ("R60", "PAUSED_EXTERNAL")


def test_user_accepted_is_discriminated_by_the_immutable_start() -> None:
    """`03 v2.1` §7: the second `REVALIDATED` row requires an existing start."""
    first = resolve(
        "USER_ACCEPTANCE",
        "USER_ACCEPTED",
        ResolutionContext(
            planning_entered=True, experiment_started=False, user_acceptance_mode="REVALIDATED"
        ),
    )
    again = resolve(
        "USER_ACCEPTANCE",
        "USER_ACCEPTED",
        ResolutionContext(
            planning_entered=True, experiment_started=True, user_acceptance_mode="REVALIDATED"
        ),
    )
    assert first.rule.id == "R13"
    assert again.rule.id == "R14"


def test_a_multi_target_rule_refuses_when_routing_names_no_target() -> None:
    """`03 v2.1` §9.1: an uncomputed target is a refusal, not a default."""
    context = ResolutionContext(routed_target=None)
    with pytest.raises(UnroutableTarget):
        resolve("REWORK_REQUIRED", "TR_REWORK_ROUTED", context)

    routed = resolve(
        "REWORK_REQUIRED",
        "TR_REWORK_ROUTED",
        ResolutionContext(routed_target="CLARIFICATION"),
    )
    assert routed.target == "CLARIFICATION"


def test_a_target_outside_the_rules_own_targets_is_refused() -> None:
    """A routing engine cannot widen the rule: `EXECUTION` is not a rework source."""
    with pytest.raises(UnroutableTarget):
        resolve(
            "REWORK_REQUIRED",
            "TR_REWORK_ROUTED",
            ResolutionContext(routed_target="EXECUTION"),
        )


def test_a_safe_stop_before_the_first_action_keeps_its_stop_guard() -> None:
    """Развязка `STOP_TRIGGERED` по решению Кирилла от 7 сентября 2026.

    Before the first external action the stop is R33, the only row demanding
    `G22_STOP_JUSTIFIED` and the record that no `G24_COUNTABLE_EXTERNAL_ACTION`
    happened. After the first action §7 строка 19 takes over. Choosing R19 in
    both cases — as a blanket "named row wins" precedence would — silently drops
    that guard and that record.
    """
    before = ResolutionContext(planning_entered=True, countable_external_action=False)
    after = ResolutionContext(planning_entered=True, countable_external_action=True)

    stop_before = resolve("EXECUTION", "STOP_TRIGGERED", before)
    assert stop_before.rule.id == "R33"
    assert "G22_STOP_JUSTIFIED" in stop_before.rule.guard_ids
    assert "G24_COUNTABLE_EXTERNAL_ACTION" in stop_before.rule.required_records

    assert resolve("EXECUTION", "STOP_TRIGGERED", after).rule.id == "R19"

    # `EVIDENCE_COLLECTION` keeps its own row in both cases, stop guard included.
    for context in (before, after):
        evidence = resolve("EVIDENCE_COLLECTION", "STOP_TRIGGERED", context)
        assert evidence.rule.id == "R23"
        assert "G22_STOP_JUSTIFIED" in evidence.rule.guard_ids

    # The other non-terminal states after Planning remain R33's.
    assert resolve("DOSSIER_ASSEMBLY", "STOP_TRIGGERED", before).rule.id == "R33"
    assert resolve("REVIEW_CONDITION_HANDLING", "STOP_TRIGGERED", before).rule.id == "R33"


def test_the_other_triggers_of_r19_are_not_touched_by_that_split() -> None:
    """Only `STOP_TRIGGERED` carries the extra qualification on §7 строка 19."""
    before = ResolutionContext(planning_entered=True, countable_external_action=False)
    for trigger_id in ("SUCCESS_TRIGGERED", "REVIEW_TRIGGERED", "EXPERIMENT_DEADLINE_REACHED"):
        assert resolve("EXECUTION", trigger_id, before).rule.id == "R19"


def test_preparation_timers_stop_at_the_first_user_acceptance() -> None:
    """`03 v2.1` §10.1: the budget runs to the first `USER_ACCEPTANCE`, not beyond.

    `REWORK_REQUIRED` is reachable both before that acceptance and long after it
    — a return from `USER_RETURNED`, for instance — so the state alone cannot
    tell the two apart and the fact is read from the ledger.
    """
    preparing = ResolutionContext(first_user_acceptance_entered=False)
    after_acceptance = ResolutionContext(
        planning_entered=True, first_user_acceptance_entered=True, experiment_started=True
    )
    assert resolve("REWORK_REQUIRED", "PREPARATION_BUDGET_CHECK", preparing).rule.id == "R65"
    assert resolve("REWORK_REQUIRED", "PREPARATION_LIMIT_REACHED", preparing).rule.id == "R66"

    for trigger_id in ("PREPARATION_BUDGET_CHECK", "PREPARATION_LIMIT_REACHED"):
        with pytest.raises(NoRuleApplies):
            resolve("REWORK_REQUIRED", trigger_id, after_acceptance)
        with pytest.raises(NoRuleApplies):
            resolve("REVALIDATION_REQUIRED", trigger_id, after_acceptance)


def test_no_key_is_ambiguous_any_more() -> None:
    """Exhaustive: one rule or none for every (state, trigger, context).

    Every combination of the authoritative flags, of the three return states and
    of the four `USER_ACCEPTANCE` mode values is checked against every state and
    every trigger of the registry. Nothing is sampled: determinism is a claim
    about all reachable contexts.

    Until `PLS-085` two keys were ambiguous on purpose — `03` described them
    twice and the descriptions disagreed, so the resolver refused rather than
    choose. `03 v2.3` names the exclusions inside the rows themselves, so the
    exception list is now empty. An empty expectation is the strongest form of
    this test: any new overlap, in either direction, fails it.
    """
    ambiguous = set()
    for state, trigger_id in _keys():
        base = [
            rule
            for rule in RULE_CATALOG
            if trigger_id in rule.triggers
            and state in rule.source_states
            and state not in rule.excluded_states
        ]
        if len(base) < 2:
            continue  # one rule or none: no context can make it ambiguous
        for context in CONTEXTS:
            found = candidates(state, trigger_id, context)
            if len(found) > 1:
                ambiguous.add((state, trigger_id))
                break
    assert ambiguous == set()


def test_a_material_change_in_a_pause_resolves_to_r53_alone() -> None:
    """`03 v2.3` §9 строка 5 (`PLS-085`) carries the requirements of both rows.

    The row that wins is the one whose guard describes the situation — a change
    found by the freshness check that §6 prescribes on leaving the pause — and
    it keeps materiality by section 15 from the row it displaced, together with
    that row's records and its demand for a confirmation of the new version.
    Nothing of §8 строка 12 is lost by the choice.
    """
    resolution = resolve("PAUSED_USER", "MATERIAL_CHANGE_DETECTED", ResolutionContext())
    assert resolution.rule.id == "R53"
    assert resolution.target == "REVALIDATION_REQUIRED"

    rule = RULES_BY_ID["R53"]
    assert "раздел 15" in rule.guard_text and "Freshness check" in rule.guard_text
    for record in ("аннулированные гейты", "затронутые действия", "аннулированные подтверждения"):
        assert record in rule.required_records, record
    assert "да на новую версию" in rule.confirmation


def test_a_lost_relevance_in_a_pause_after_planning_routes_by_the_predicate() -> None:
    """`03 v2.3` §9 строка 7 (`PLS-085`) routes instead of closing directly.

    Choosing the old direct route would have skipped `EVIDENCE_COLLECTION`
    exactly when the `PLS-068` predicate is true — that is, when a performed
    external action or a received external answer has neither a registered piece
    of evidence nor a disclosed gap — which is the data loss §9.1 exists to
    prevent. Both branches end in `EXPERIMENT_CLOSURE` (§7), so routing loses
    nothing the direct route had.
    """
    with_data = ResolutionContext(planning_entered=True, unrecorded_available_data=True)
    without = ResolutionContext(planning_entered=True, unrecorded_available_data=False)

    for context, expected in ((with_data, "EVIDENCE_COLLECTION"), (without, "EXPERIMENT_CLOSURE")):
        resolution = resolve("PAUSED_USER", "RELEVANCE_LOST", context)
        assert resolution.rule.id == "R55"
        assert resolution.target == expected

    rule = RULES_BY_ID["R55"]
    assert rule.multi_target and rule.routing is not None
    assert "действие/его отсутствие" in rule.required_records  # its own, absent from §9 16
    assert "значение предиката" in rule.required_records  # taken from §9 16

    # The neighbouring pre-Planning row is unaffected: it still resolves alone.
    before = ResolutionContext(planning_entered=False, return_state="INTAKE")
    assert resolve("PAUSED_USER", "RELEVANCE_LOST", before).rule.id == "R54"


def test_the_exclusions_are_in_the_rows_and_no_priority_rule_exists() -> None:
    """How the two overlaps were resolved, asserted on the catalogue.

    `PLS-085` excludes `PAUSED_USER` inside §8 строка 12 and §9 строка 16 — in
    the text of the rows — rather than reviving a precedence of named rows over
    described sets. That precedence was tried once and lost a guard
    (`PLS-080`), so the catalogue must not carry it: the resolver gets one rule
    per key because the sets no longer intersect, not because it prefers one.
    """
    for rule_id in ("R39", "R64"):
        rule = RULES_BY_ID[rule_id]
        assert "PAUSED_USER" in rule.source_states  # the described set still covers it…
        assert "PAUSED_USER" in rule.excluded_states  # …and the row excludes it by name

    # The displaced rows keep working everywhere else.
    assert resolve("EXECUTION", "MATERIAL_CHANGE_DETECTED", ResolutionContext()).rule.id == "R39"
    after_planning = ResolutionContext(planning_entered=True, unrecorded_available_data=False)
    assert resolve("EXECUTION", "RELEVANCE_LOST", after_planning).rule.id == "R64"


def test_an_ambiguous_input_would_still_fail_closed() -> None:
    """The refusal path stays exercised even though no live input reaches it."""
    withdrawn = RULES_BY_ID["R32"]
    duplicate = replace(withdrawn, withdrawn="")
    with patch.object(resolver, "RULE_CATALOG", RULE_CATALOG + (duplicate,)):
        with pytest.raises(AmbiguousRule) as raised:
            resolve("INTAKE", "PRE_EXPERIMENT_DISMISSED", ResolutionContext())
    assert {rule.id for rule in raised.value.candidates} == {"R03", "R32"}


# --- T20 partial: `03 v2.1` §11 forbidden routes ---------------------------


def test_no_rule_routes_review_condition_handling_straight_into_execution() -> None:
    """`03` §11 строка 4: the way back runs through `USER_ACCEPTANCE/RESUMPTION_ONLY`."""
    for rule in RULE_CATALOG:
        if "REVIEW_CONDITION_HANDLING" in rule.source_states:
            assert "EXECUTION" not in rule.targets
    assert RULES_BY_ID["R44"].target_mode == "RESUMPTION_ONLY"


def test_execution_is_reachable_only_through_an_acceptance_or_a_checked_resume() -> None:
    """`03` §11 строки 1 и 8: no route enters Execution unguarded.

    Five rules name `EXECUTION` as a target, and each carries the guard `03`
    demands for its route: the two acceptances and the resumption go through
    `USER_ACCEPTANCE`; the continuation inside a live run needs a live authority;
    and the return from `PAUSED_USER` needs a freshness check, because §11
    строка 8 forbids resuming without one. Nothing else reaches Execution.
    """
    entering = [rule for rule in RULE_CATALOG if "EXECUTION" in rule.targets]
    assert {rule.id for rule in entering} == {"R13", "R14", "R20", "R45", "R52"}
    for rule in entering:
        if rule.id == "R20":  # `EVIDENCE_COLLECTION` → `EXECUTION` inside a live run
            assert "G09_ACTION_AUTHORIZED" in rule.guard_ids
        elif rule.id == "R52":  # return from a pause to the recorded state
            assert rule.source_states == frozenset({"PAUSED_USER"})
            assert "G14_FRESHNESS_CHECKED" in rule.guard_ids
        else:
            assert "USER_ACCEPTANCE" in rule.source_states


def test_terminal_states_are_reachable_only_from_decision_update() -> None:
    """`03` §11 строки 6, 7 and §11 итог: one exception, `G25`, and no other."""
    for terminal in ("CLOSED_COUNTED", "CLOSED_NOT_COUNTED"):
        sources = {
            state
            for rule in RULE_CATALOG
            if terminal in rule.targets
            for state in rule.source_states
        }
        assert sources == {"DECISION_UPDATE"}

    rejecting = [rule for rule in RULE_CATALOG if "REJECTED_BEFORE_EXECUTION" in rule.targets]
    assert [rule.id for rule in rejecting] == ["R15"]
    assert rejecting[0].modes == frozenset({"INITIAL"})
    assert "G25_INITIAL_REJECTION_ONLY" in rejecting[0].guard_ids


def test_closed_counted_requires_the_counted_discriminator() -> None:
    """`03` §11 строка 7: without `G18_COUNTED` only `CLOSED_NOT_COUNTED` remains."""
    resolution = resolve("DECISION_UPDATE", "DECISION_RECORDED", ResolutionContext(counted=False))
    assert resolution.target == "CLOSED_NOT_COUNTED"


def test_a_terminal_case_has_no_rule_that_changes_its_state() -> None:
    """`03` §11 строка 12: late evidence or a linked case, never a reopening."""
    for state in ("CLOSED_COUNTED", "CLOSED_NOT_COUNTED", "REJECTED_BEFORE_EXECUTION"):
        for trigger_id in TRIGGERS:
            for context in (ResolutionContext(), ResolutionContext(planning_entered=True)):
                for rule in candidates(state, trigger_id, context):
                    assert rule.outcome_kind in (
                        OutcomeKind.TERMINAL_ANNOTATION,
                        OutcomeKind.LINKED_CASE_CREATION,
                    )
                    assert not rule.targets


def test_day_14_never_extends_a_started_experiment() -> None:
    """`03` §11 строка 10: the absolute deadline only closes."""
    started = ResolutionContext(planning_entered=True, experiment_started=True)
    assert resolve("EXECUTION", "DAY_14_REACHED", started).rule.id == "R75"
    assert resolve("EXECUTION", "DAY_14_REACHED", started).target == "EVIDENCE_COLLECTION"
    holding = resolve("DECISION_UPDATE", "DAY_14_REACHED", started)
    assert holding.rule.outcome_kind is OutcomeKind.SELF_TRANSITION
    assert holding.target is None


def test_an_administrative_disposition_never_names_a_target_state() -> None:
    """`PLS-063`: the entry is closed administratively, no sixth status appears."""
    for rule in RULE_CATALOG:
        if rule.outcome_kind is OutcomeKind.ADMINISTRATIVE_DISPOSITION:
            assert not rule.targets
            assert "G27_PRE_EXPERIMENT_DISMISSIBLE" in rule.guard_ids


def test_active_states_cover_the_wait_rules_of_03_9() -> None:
    """R49/R50 apply to an active state waiting on Кирилл, never to a paused one."""
    for rule_id in ("R49", "R50"):
        assert RULES_BY_ID[rule_id].source_states == ACTIVE_STATES

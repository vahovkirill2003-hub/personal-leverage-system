"""TB-06 (first part): RuleCatalog, TriggerRegistry and the resolver.

T01 partial per `PLS-069`–`PLS-072`: the catalogue is complete at 78 rules, adds
nothing `03 v2.1` does not contain, and every rule reaches exactly one command
of the `17 v0.3` §1.2 registry. T20 partial: the twelve forbidden rows of `03`
§11 have no route through the resolver.

The catalogue's counts are checked against `17 v0.3` §1.3 and its command
coverage against §1.5 — both transcribed here from the specification, so a test
passes because the catalogue agrees with the accepted text and not because both
were generated from the same source.

No fixture carries personal data: the only inputs here are state names, trigger
identifiers and boolean context (`22` §0.3).
"""

from __future__ import annotations

from itertools import product

import pytest

from pls.state_machine import ACTIVE_STATES, STATES
from pls.state_machine.resolver import (
    AmbiguousRule,
    NoRuleApplies,
    UnroutableTarget,
    candidates,
    resolve,
)
from pls.state_machine.rules import (
    RULE_CATALOG,
    RULES_BY_ID,
    SECTION_COUNTS,
    USER_ACCEPTANCE_MODES,
    OutcomeKind,
    ResolutionContext,
)
from pls.state_machine.triggers import (
    JOURNAL_ONLY_EVENTS,
    PRODUCT_EVENTS,
    TRIGGERS,
    UnknownTrigger,
)

# `17 v0.3` §1.3, таблица «Источник в 03 → Правил».
SPEC_SECTION_COUNTS = {
    "03 §7": 27,
    "03 §8": 21,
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
    OutcomeKind.ADMINISTRATIVE_DISPOSITION: 7,
    OutcomeKind.TERMINAL_ANNOTATION: 1,
    OutcomeKind.LINKED_CASE_CREATION: 1,
}

# `17 v0.3` §1.5, таблица «Команда → Правила», 78/78.
SPEC_COMMAND_COVERAGE = {
    "SubmitOpportunity": ["R01"],
    "CompleteStage": ["R02", "R04", "R06", "R08"],
    "DismissPreExperiment": ["R03", "R05", "R07", "R32", "R54", "R63", "R69"],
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
    for flags in product([False, True], repeat=8):
        planning, started, action, prep, load, deferred, counted, unrecorded = flags
        for return_state in (None, "INTAKE", "EXECUTION"):
            out.append(
                ResolutionContext(
                    planning_entered=planning,
                    experiment_started=started,
                    countable_external_action=action,
                    preparation_suspended=prep,
                    workload_suspended=load,
                    deferred_decision_pending=deferred,
                    counted=counted,
                    unrecorded_available_data=unrecorded,
                    return_state=return_state,
                )
            )
    return out


CONTEXTS = _contexts()


def _keys() -> list[tuple[str, str | None, str]]:
    keys = []
    for state in sorted(STATES):
        modes = sorted(USER_ACCEPTANCE_MODES) if state == "USER_ACCEPTANCE" else [None]
        for mode, trigger_id in product(modes, sorted(TRIGGERS)):
            keys.append((state, mode, trigger_id))
    return keys


# --- RuleCatalog: `17 v0.3` §1.3 -------------------------------------------


def test_the_catalogue_holds_exactly_78_rules() -> None:
    assert len(RULE_CATALOG) == 78
    assert len(RULES_BY_ID) == 78
    assert [rule.id for rule in RULE_CATALOG] == [f"R{n:02d}" for n in range(1, 79)]


def test_each_source_table_contributes_the_rules_17_counts() -> None:
    assert SECTION_COUNTS == SPEC_SECTION_COUNTS
    assert sum(SPEC_SECTION_COUNTS.values()) == 78


def test_every_rule_has_exactly_one_outcome_kind_in_the_stated_proportions() -> None:
    counted = {kind: 0 for kind in OutcomeKind}
    for rule in RULE_CATALOG:
        counted[rule.outcome_kind] += 1
    assert counted == SPEC_OUTCOME_COUNTS


def test_every_rule_names_its_row_in_03() -> None:
    """A catalogue entry that cannot be traced to a row is a rule of its own."""
    for rule in RULE_CATALOG:
        assert rule.source.startswith("03 v2.1 §")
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


def test_command_coverage_is_78_of_78() -> None:
    """`17 v0.3` §1.5: exactly one command path per rule, no rule left over."""
    actual: dict[str, list[str]] = {}
    for rule in RULE_CATALOG:
        actual.setdefault(rule.command, []).append(rule.id)
    assert {k: sorted(v) for k, v in actual.items()} == {
        k: sorted(v) for k, v in SPEC_COMMAND_COVERAGE.items()
    }
    assert sum(len(v) for v in SPEC_COMMAND_COVERAGE.values()) == 78


def test_multi_target_rules_carry_a_routing_predicate() -> None:
    """`03 v2.1` §9.1: several admissible targets, one computed choice."""
    multi = [rule for rule in RULE_CATALOG if rule.multi_target]
    assert {rule.id for rule in multi} == {"R38", "R40", "R52", "R64", "R68"}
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


# --- TriggerRegistry: `17 v0.3` §1.4 ---------------------------------------


def test_the_registry_is_closed_at_65_identifiers() -> None:
    assert len(TRIGGERS) == 65
    kinds = {kind: 0 for kind in ("product", "product_split", "technical")}
    for entry in TRIGGERS.values():
        kinds[entry.kind] += 1
    # 52 события §4 − 5 journal-only − 1 расщеплённое = 46 прямых product-триггеров
    assert kinds == {"product": 46, "product_split": 2, "technical": 17}
    assert len(PRODUCT_EVENTS) == 52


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


def test_every_technical_trigger_serves_the_rule_17_binds_it_to() -> None:
    for entry in TRIGGERS.values():
        if entry.kind != "technical":
            continue
        (rule_id,) = entry.rule_ids
        assert entry.id in RULES_BY_ID[rule_id].triggers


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
        ResolutionContext(planning_entered=True, experiment_started=False),
        mode="REVALIDATED",
    )
    again = resolve(
        "USER_ACCEPTANCE",
        "USER_ACCEPTED",
        ResolutionContext(planning_entered=True, experiment_started=True),
        mode="REVALIDATED",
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


def test_named_rows_win_over_described_sets_for_the_same_trigger() -> None:
    """`03` §7 names `EXECUTION` and `EVIDENCE_COLLECTION` for `STOP_TRIGGERED`.

    §8 describes "любое нетерминальное состояние ... до первого действия" for the
    same trigger. Without the exclusion both rules would admit `EXECUTION`, and
    the resolver would have to choose — which `17 v0.3` §1.4 forbids.
    """
    after_planning = ResolutionContext(planning_entered=True)
    assert resolve("EXECUTION", "STOP_TRIGGERED", after_planning).rule.id == "R19"
    assert resolve("EVIDENCE_COLLECTION", "STOP_TRIGGERED", after_planning).rule.id == "R23"
    assert resolve("DOSSIER_ASSEMBLY", "STOP_TRIGGERED", after_planning).rule.id == "R33"


def test_resolution_is_deterministic_for_every_key_except_the_known_defect() -> None:
    """Exhaustive: one rule or a refusal for every (state, mode, trigger, context).

    The three keys listed here are the open specification defect recorded in the
    task report: `03 v2.1` writes the administrative dismissal of a pre-Planning
    entry three times (§7 строки 3, 5, 7; §8 строка 5; §10.1 строка 5), and the
    rows are not distinguishable from one another. Until that is resolved by
    Кирилл the resolver refuses, and this test holds the refusal in place so the
    defect cannot be forgotten or quietly papered over with a precedence rule.
    """
    known_defect = {
        ("INTAKE", None, "PRE_EXPERIMENT_DISMISSED"),
        ("CLARIFICATION", None, "PRE_EXPERIMENT_DISMISSED"),
        ("FACT_UNKNOWN_MAPPING", None, "PRE_EXPERIMENT_DISMISSED"),
    }
    ambiguous = set()
    for state, mode, trigger_id in _keys():
        for context in CONTEXTS:
            found = candidates(state, trigger_id, context, mode=mode)
            if len(found) > 1:
                ambiguous.add((state, mode, trigger_id))
                break
    assert ambiguous == known_defect


def test_the_known_defect_fails_closed() -> None:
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
            assert "G09_ACTION_AUTHORIZED" in rule.guards
        elif rule.id == "R52":  # return from a pause to the recorded state
            assert rule.source_states == frozenset({"PAUSED_USER"})
            assert "G14_FRESHNESS_CHECKED" in rule.guards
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
    assert "G25_INITIAL_REJECTION_ONLY" in rejecting[0].guards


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
            assert "G27_PRE_EXPERIMENT_DISMISSIBLE" in rule.guards


def test_active_states_cover_the_wait_rules_of_03_9() -> None:
    """R49/R50 apply to an active state waiting on Кирилл, never to a paused one."""
    for rule_id in ("R49", "R50"):
        assert RULES_BY_ID[rule_id].source_states == ACTIVE_STATES

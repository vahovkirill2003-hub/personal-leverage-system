"""TB-07 part 1: the closed command registry of `17 v0.6` §1.2.

T01 partial (`PLS-071`): every rule of the catalogue has exactly one command
path, that path is a registered command, and no rule is executed outside the
registry (§1.5). Pure tests: nothing here needs a database.
"""

from __future__ import annotations

import pytest

from pls.state_machine.commands import (
    COMMAND_REGISTRY,
    COMMANDS_BY_NAME,
    UnknownCommand,
    _actor_types,
    actor_may_issue,
    registry_entry,
)
from pls.state_machine.rules import ALL_RULES, RULE_CATALOG

#: `17 v0.6` §1.5, the 13 registry rows that execute no rule of `03`.
SPEC_ROWS_WITHOUT_RULES = {
    "ProvideClarification / ProvideFact",
    "OpenGateAttempt",
    "RecordPassFindings",
    "SubmitGateProposal",
    "IssueDecisionIntent",
    "OpenCycleReview / ResolveCycleReview",
    "EnterDiagnosticHold / ExitDiagnosticHold",
    "ConfirmRestoreResume",
    "EnterTransportMaintenance / ExitTransportMaintenance",
    "SupersedePendingIntents",
    "RecomputeProjection",
    "ReloadEvidenceObject",
    "RegisterDefect",
}


def test_the_registry_has_43_rows_in_three_groups() -> None:
    """§1.2: 24 commands of v0.1, 16 domain commands, 3 recovery commands."""
    assert len(COMMAND_REGISTRY) == 43
    labels = [entry.label for entry in COMMAND_REGISTRY]
    assert labels[23] == "SupersedePendingIntents"
    assert labels[24] == "CompleteStage"
    assert labels[39] == "BlockUnapprovedExpense"
    assert labels[40:] == ["RecomputeProjection", "ReloadEvidenceObject", "RegisterDefect"]


def test_no_command_name_is_registered_twice() -> None:
    names = [name for entry in COMMAND_REGISTRY for name in entry.names]
    assert len(names) == len(set(names)) == len(COMMANDS_BY_NAME)


def test_every_rule_names_a_registered_command() -> None:
    """§1.5: no rule is executed outside the registry, the withdrawn R32 included."""
    unregistered = {
        rule.id: rule.command for rule in ALL_RULES if rule.command not in COMMANDS_BY_NAME
    }
    assert unregistered == {}


def test_thirty_rows_carry_rules_and_thirteen_do_not() -> None:
    """§1.5: 77 active rules over 30 rows; the other 13 rows execute none."""
    with_rules = {registry_entry(rule.command).label for rule in RULE_CATALOG}
    without = {entry.label for entry in COMMAND_REGISTRY} - with_rules
    assert len(RULE_CATALOG) == 77
    assert len(with_rules) == 30
    assert without == SPEC_ROWS_WITHOUT_RULES


def test_an_unregistered_name_is_refused() -> None:
    """`CLAUDE.md`: a write path outside the registry does not exist."""
    with pytest.raises(UnknownCommand):
        registry_entry("ForceTransition")
    with pytest.raises(UnknownCommand):
        actor_may_issue("submitopportunity", "user")


@pytest.mark.parametrize(
    ("actor", "expected"),
    [
        ("Кирилл", {"user"}),
        ("Кирилл (callback)", {"user"}),
        ("system (Gate Engine)", {"system"}),
        ("system→Кирилл", {"system", "user"}),
        ("scheduler", {"timer"}),
        ("admin/system(restore)", {"admin", "system"}),
        ("system (роль reviewer)", {"system"}),
        ("system(recovery)/admin/роль reviewer", {"system", "admin"}),
    ],
)
def test_actor_types_follow_the_actor_column(actor: str, expected: set[str]) -> None:
    assert _actor_types(actor) == expected


def test_an_unknown_actor_token_is_refused() -> None:
    with pytest.raises(ValueError, match="no actor type"):
        _actor_types("system/agent")


def test_actor_checks_on_registered_commands() -> None:
    assert actor_may_issue("FireTimer", "timer")
    assert not actor_may_issue("FireTimer", "user")
    assert actor_may_issue("CloseCaseByUser", "user")
    assert not actor_may_issue("CloseCaseByUser", "system")
    assert not actor_may_issue("EnterTransportMaintenance", "system")
    assert actor_may_issue("RecordEvidence", "system")
    assert not actor_may_issue("RecordPassFindings", "agent_run")

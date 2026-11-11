"""The closed command registry of `17 v0.6` §1.2 (TB-07, part 1).

`CLAUDE.md` puts it bluntly: a write path outside this registry does not exist.
This module is the registry in executable form. It is a transcription of the
§1.2 table, not a second source: 43 rows (24 from `17 v0.1`, 16 domain commands
of the rules, 3 recovery commands of `PLS-073`), in the table's order, each row
with its command names and its actor column verbatim.

A row may name two commands (`ProvideClarification` / `ProvideFact`); the row is
the registry entry, the names are how a rule or a caller refers to it. §1.5
counts rows: 30 rows carry rules, 13 do not.

Actor types are derived from the actor column by a fixed token table, so the
derivation is checkable rather than retyped by hand:

* `Кирилл` is the `user` actor type of `14` §3 `event.actor_type`;
* `system`, with or without the component in brackets, is `system`;
* `scheduler` is `timer`: the scheduler fires timers, and `FireTimer` events are
  written with `actor_type = 'timer'`;
* `admin` is `admin`;
* `роль reviewer` is `system`: row `ReclassifyDefect` writes it as
  "system (роль reviewer)", so the reviewer is a role the system actor carries,
  not an actor type of its own.

Nothing here executes a command. Coverage and actor checks are what part 1
provides; the effects of each command are the later parts of TB-07.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pls.event_ledger import ACTOR_TYPES


class UnknownCommand(LookupError):
    """A command name that the §1.2 registry does not contain."""


@dataclass(frozen=True)
class RegistryEntry:
    """One row of the `17 v0.6` §1.2 table."""

    names: tuple[str, ...]
    actor: str
    actor_types: frozenset[str]

    @property
    def label(self) -> str:
        return " / ".join(self.names)


_ACTOR_TOKENS: dict[str, str] = {
    "Кирилл": "user",
    "system": "system",
    "scheduler": "timer",
    "admin": "admin",
    "роль reviewer": "system",
}


def _actor_types(actor: str) -> frozenset[str]:
    """Derive actor types from the §1.2 actor column, refusing unknown tokens."""
    # "system (Gate Engine)", "system(recovery)", "Кирилл (callback)": the bracket
    # names a component or a channel, not another actor.
    plain = re.sub(r"\s*\((?!роль)[^)]*\)", "", actor)
    plain = re.sub(r"\(роль reviewer\)", "/роль reviewer", plain)
    types: set[str] = set()
    for token in re.split(r"/|→", plain):
        token = token.strip()
        if token not in _ACTOR_TOKENS:
            raise ValueError(f"actor token {token!r} of {actor!r} has no actor type")
        types.add(_ACTOR_TOKENS[token])
    assert types <= ACTOR_TYPES
    return frozenset(types)


def _row(names: str, actor: str) -> RegistryEntry:
    return RegistryEntry(
        names=tuple(name.strip() for name in names.split("/")),
        actor=actor,
        actor_types=_actor_types(actor),
    )


#: `17 v0.6` §1.2, in table order.
COMMAND_REGISTRY: tuple[RegistryEntry, ...] = (
    # 24 commands of `17 v0.1`
    _row("SubmitOpportunity", "Кирилл"),
    _row("ProvideClarification / ProvideFact", "Кирилл"),
    _row("DismissPreExperiment", "system/Кирилл"),
    _row("PublishRevision", "system (Revision Manager)"),
    _row("OpenGateAttempt", "system (Gate Engine)"),
    _row("RecordPassFindings", "system (Agent Runtime)"),
    _row("SubmitGateProposal", "system"),
    _row("CommitGateRecord", "system (Gate Engine)"),
    _row("IssueDecisionIntent", "system"),
    _row("ConsumeDecisionIntent", "Кирилл (callback)"),
    _row("GrantAuthority / RequestExpense", "system→Кирилл"),
    _row("RecordExternalAction", "Кирилл"),
    _row("RecordEvidence / RecordAttestation", "Кирилл/system"),
    _row("RecordConditionOutcome", "system/Кирилл"),
    _row("OpenCycleReview / ResolveCycleReview", "system→Кирилл"),
    _row("CompleteClosure", "system"),
    _row("CommitDecisionUpdate", "Кирилл"),
    _row("RegisterLateEvidence", "Кирилл/system"),
    _row("CreateLinkedCase", "Кирилл"),
    _row("FireTimer", "scheduler"),
    _row("EnterDiagnosticHold / ExitDiagnosticHold", "system(recovery)/admin"),
    _row("ConfirmRestoreResume", "Кирилл"),
    _row("EnterTransportMaintenance / ExitTransportMaintenance", "admin"),
    _row("SupersedePendingIntents", "admin/system(restore)"),
    # 16 domain commands of the rules (`PLS-069`)
    _row("CompleteStage", "system"),
    _row("SkipPlannedAction", "Кирилл/system"),
    _row("RouteRework", "system"),
    _row("RouteRevalidation", "system"),
    _row("DetectMaterialChange", "system"),
    _row("ResolveEscalation", "Кирилл"),
    _row("ReclassifyDefect", "system (роль reviewer)"),
    _row("ResumeFromPause", "system/Кирилл"),
    _row("RecordRelevanceOutcome", "Кирилл/system"),
    _row("StartExternalWait", "system"),
    _row("RecordExternalResponse", "Кирилл/system"),
    _row("GrantAdditionalTime", "Кирилл"),
    _row("NarrowScopeOrAddData", "Кирилл"),
    _row("CloseCaseByUser", "Кирилл"),
    _row("RecordWorkloadOutcome", "system/Кирилл"),
    _row("BlockUnapprovedExpense", "system"),
    # 3 recovery commands (`PLS-073`)
    _row("RecomputeProjection", "system(recovery)/admin"),
    _row("ReloadEvidenceObject", "system(recovery)/admin"),
    _row("RegisterDefect", "system(recovery)/admin/роль reviewer"),
)

COMMANDS_BY_NAME: dict[str, RegistryEntry] = {
    name: entry for entry in COMMAND_REGISTRY for name in entry.names
}


def registry_entry(name: str) -> RegistryEntry:
    """The §1.2 row of a command name; an unregistered name is refused."""
    try:
        return COMMANDS_BY_NAME[name]
    except KeyError:
        raise UnknownCommand(f"{name!r} is not a command of `17 v0.6` §1.2") from None


def actor_may_issue(name: str, actor_type: str) -> bool:
    """Whether `actor_type` is one of the actors §1.2 names for this command."""
    return actor_type in registry_entry(name).actor_types

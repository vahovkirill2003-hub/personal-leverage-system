"""Rule resolver — one rule per input or none at all (`17 v0.3` §1.4).

The resolver answers a single question: given the case's current state, a
trigger from the closed registry, and the authoritative context of the case,
which rule of `03 v2.1` applies? It returns exactly one rule or refuses. Zero
candidates and more than one candidate are both refusals without partial effect
— never a default, never the first match.

The `USER_ACCEPTANCE` mode is part of that context and reaches the resolver only
through it. Taking it as a separate argument as well would give one fact two
sources — the case's and the caller's — with nothing saying which wins.

Order of refusal matters. An identifier outside the registry is rejected before
any state is read (`17 v0.3` §1.4): an unknown input is not a failed command
against a case, it is not a command at all, and it must not become a reason to
lock a row.

The resolver reads context, never proposals. `03 v2.1` §9.1 п. 4 refuses a
caller-supplied target; a caller-supplied discriminator would be the same defect
under another name, so `ResolutionContext` carries only facts read from
committed records.
"""

from __future__ import annotations

from dataclasses import dataclass

from pls.state_machine import TransitionRejected
from pls.state_machine.context import ResolutionContext
from pls.state_machine.rules import RULE_CATALOG, Rule
from pls.state_machine.triggers import UnknownTrigger, trigger


class NoRuleApplies(TransitionRejected):
    """No rule of `03` covers this input; the command is refused (fail closed)."""


class AmbiguousRule(TransitionRejected):
    """More than one rule survived; `17 v0.3` §1.4 forbids choosing between them."""

    def __init__(self, candidates: tuple[Rule, ...]) -> None:
        self.candidates = candidates
        super().__init__(
            "resolution is ambiguous between " + ", ".join(rule.id for rule in candidates)
        )


class UnroutableTarget(TransitionRejected):
    """A multi-target rule's routing predicate could not name one of its targets.

    `03 v2.1` §9.1 requires the target to be computed from authoritative records.
    When that computation yields nothing — or yields a state the rule does not
    admit — there is no default to fall back to.
    """


@dataclass(frozen=True)
class Resolution:
    """The one rule that applies, with the target it commits to."""

    rule: Rule
    target: str | None
    target_mode: str | None


def candidates(
    state: str | None,
    trigger_id: str,
    context: ResolutionContext,
) -> tuple[Rule, ...]:
    """Every rule admitting this input, in catalogue order.

    Exposed because a refusal has to be explainable: when resolution is
    ambiguous or empty, the operator needs to see what was considered.
    """
    trigger(trigger_id)  # membership of the closed type, before any state is read
    found = []
    for rule in RULE_CATALOG:
        if state is None:
            if not rule.creates_case or rule.source_states:
                continue
        else:
            if state not in rule.source_states or state in rule.excluded_states:
                continue
            if rule.modes and context.user_acceptance_mode not in rule.modes:
                continue
        if not rule.applies(trigger_id, context):
            continue
        found.append(rule)
    return tuple(found)


def resolve(
    state: str | None,
    trigger_id: str,
    context: ResolutionContext,
) -> Resolution:
    """Resolve one rule, or refuse.

    `state` is None only for the genesis of a case (`17 v0.3` §3.7), which has no
    source state to match against.
    """
    found = candidates(state, trigger_id, context)
    if not found:
        raise NoRuleApplies(
            f"no rule of `03 v2.1` covers state {state!r} with trigger {trigger_id!r}"
        )
    if len(found) > 1:
        raise AmbiguousRule(found)

    rule = found[0]
    target = rule.target_for(context)
    if rule.multi_target and target is None:
        assert rule.routing is not None  # multi-target rules always carry routing
        raise UnroutableTarget(
            f"{rule.id}: routing predicate {rule.routing.name} named no admissible target"
        )
    return Resolution(rule=rule, target=target, target_mode=rule.target_mode)


__all__ = [
    "AmbiguousRule",
    "NoRuleApplies",
    "Resolution",
    "UnknownTrigger",
    "UnroutableTarget",
    "candidates",
    "resolve",
]

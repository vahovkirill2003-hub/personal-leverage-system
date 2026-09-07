"""Executable guard requirements (`17 v0.3` §1.3, §2).

§1.3 lists "перечень guards" among a rule's mandatory attributes, and §2 makes
each guard a pure function of canonical rows and the transaction clock. A flat
tuple of identifiers cannot carry what `03 v2.1` actually writes in its guard
column: `03` §7 requires `G13_REPEAT_GATES_COMPLETE` only in mode `REVALIDATED`,
and lets `G08_FULL_USER_ACCEPTED` **or** `G12_RESUMPTION_ONLY_ACCEPTED` satisfy
the same row, with `G10_EXPENSE_AUTHORIZED` required only when the action
carries an expense.

A guard requirement therefore resolves, against the case's authoritative
context, into the alternative sets that satisfy it: the command passes when
every guard of at least one set passes. One set means "all of these"; several
mean `03` admits more than one basis, and none of them is a default — an empty
alternative list is unsatisfiable and refuses.

The prose of the `03` guard column stays on the rule as `guard_text`. It is
documentation of the source row, never the executable semantics.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product

from pls.state_machine.context import Qualifier, ResolutionContext


class GuardExpr:
    """A requirement that resolves into the guard sets satisfying it."""

    def alternatives(self, context: ResolutionContext) -> tuple[frozenset[str], ...]:
        raise NotImplementedError

    @property
    def guard_ids(self) -> frozenset[str]:
        """Every guard the expression can ever demand, conditions ignored."""
        raise NotImplementedError

    def required(self, context: ResolutionContext) -> frozenset[str]:
        """The guards demanded by every alternative — the unconditional core."""
        alternatives = self.alternatives(context)
        if not alternatives:
            return frozenset()
        return frozenset.intersection(*alternatives)


@dataclass(frozen=True)
class G(GuardExpr):
    """One guard of `03 v2.1` §5, demanded unconditionally."""

    id: str

    def alternatives(self, context: ResolutionContext) -> tuple[frozenset[str], ...]:
        return (frozenset({self.id}),)

    @property
    def guard_ids(self) -> frozenset[str]:
        return frozenset({self.id})


@dataclass(frozen=True)
class AllOf(GuardExpr):
    """Every term must be satisfied; alternatives combine pairwise."""

    terms: tuple[GuardExpr, ...]

    def alternatives(self, context: ResolutionContext) -> tuple[frozenset[str], ...]:
        combined: list[frozenset[str]] = [frozenset()]
        for term in self.terms:
            options = term.alternatives(context)
            if not options:
                return ()
            combined = [left | right for left, right in product(combined, options)]
        return tuple(dict.fromkeys(combined))

    @property
    def guard_ids(self) -> frozenset[str]:
        return (
            frozenset().union(*(term.guard_ids for term in self.terms))
            if self.terms
            else frozenset()
        )


@dataclass(frozen=True)
class AnyOf(GuardExpr):
    """`03` admits more than one basis for the same row; each stands alone."""

    terms: tuple[GuardExpr, ...]

    def alternatives(self, context: ResolutionContext) -> tuple[frozenset[str], ...]:
        options: list[frozenset[str]] = []
        for term in self.terms:
            options.extend(term.alternatives(context))
        return tuple(dict.fromkeys(options))

    @property
    def guard_ids(self) -> frozenset[str]:
        return (
            frozenset().union(*(term.guard_ids for term in self.terms))
            if self.terms
            else frozenset()
        )


@dataclass(frozen=True)
class When(GuardExpr):
    """A guard `03` demands only under a stated condition.

    When the condition does not hold the term demands nothing; it never becomes
    an alternative basis for skipping the rest of the requirement.
    """

    condition: Qualifier
    term: GuardExpr

    def alternatives(self, context: ResolutionContext) -> tuple[frozenset[str], ...]:
        if self.condition(context):
            return self.term.alternatives(context)
        return (frozenset(),)

    @property
    def guard_ids(self) -> frozenset[str]:
        return self.term.guard_ids


def all_of(*terms: GuardExpr | str) -> GuardExpr:
    return AllOf(tuple(G(t) if isinstance(t, str) else t for t in terms))


def any_of(*terms: GuardExpr | str) -> GuardExpr:
    return AnyOf(tuple(G(t) if isinstance(t, str) else t for t in terms))


def when(condition: Qualifier, *terms: GuardExpr | str) -> GuardExpr:
    return When(condition, all_of(*terms))


#: A row of `03` whose guard column states a condition in prose rather than
#: naming a guard. The condition is not thereby optional: it is checked by the
#: command that owns the rule, and the rule demands no `G`-guard of its own.
NO_GUARDS: GuardExpr = AllOf(())

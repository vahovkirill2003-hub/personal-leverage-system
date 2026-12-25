"""T01: the guard-expression grammar of `17 v0.6` §1.3 (erratum `SGV-4`).

The catalogue tests exercise two production rows (R13, R18). They do not pin
the constructors themselves. `17 v0.6` §1.3 requires that distinction to be
checked: `ВСЕ()` with no terms yields one empty alternative — a satisfiable
condition — while `ЛЮБОЕ()` with no terms yields an empty list of alternatives
and is unsatisfiable. Mixing those two representations either opens a rule
that has no admissible basis or closes a rule that names no `G`-guard.

No database: resolution of an expression is a pure function of the context.
"""

from __future__ import annotations

from pls.state_machine.context import BEFORE_PLANNING, ResolutionContext
from pls.state_machine.guard_expr import NO_GUARDS, all_of, any_of, when

CONTEXT = ResolutionContext()


def test_a_single_guard_resolves_to_one_singleton_alternative() -> None:
    expression = all_of("G27_PRE_EXPERIMENT_DISMISSIBLE")
    assert expression.alternatives(CONTEXT) == (frozenset({"G27_PRE_EXPERIMENT_DISMISSIBLE"}),)
    assert expression.guard_ids == frozenset({"G27_PRE_EXPERIMENT_DISMISSIBLE"})
    assert expression.required(CONTEXT) == frozenset({"G27_PRE_EXPERIMENT_DISMISSIBLE"})


def test_all_of_with_no_terms_is_one_empty_alternative() -> None:
    """`ВСЕ()` — основание есть и проверок не требует (`17 v0.6` §1.3)."""
    assert all_of().alternatives(CONTEXT) == (frozenset(),)
    assert NO_GUARDS.alternatives(CONTEXT) == (frozenset(),)
    assert NO_GUARDS.required(CONTEXT) == frozenset()
    assert NO_GUARDS.guard_ids == frozenset()


def test_any_of_with_no_terms_is_an_empty_list_of_alternatives() -> None:
    """`ЛЮБОЕ()` — ни одного допустимого основания; правило неисполнимо."""
    assert any_of().alternatives(CONTEXT) == ()
    assert any_of().required(CONTEXT) == frozenset()
    # The two empty cases must not share a representation.
    assert all_of().alternatives(CONTEXT) != any_of().alternatives(CONTEXT)


def test_all_of_propagates_an_unsatisfiable_term() -> None:
    """If any conjunct yields no alternative, the conjunction yields none."""
    assert all_of("G09_ACTION_AUTHORIZED", any_of()).alternatives(CONTEXT) == ()


def test_any_of_keeps_equal_bases_apart() -> None:
    """Each basis stands alone; they are not merged into one required set."""
    alternatives = any_of("G08_FULL_USER_ACCEPTED", "G12_RESUMPTION_ONLY_ACCEPTED").alternatives(
        CONTEXT
    )
    assert alternatives == (
        frozenset({"G08_FULL_USER_ACCEPTED"}),
        frozenset({"G12_RESUMPTION_ONLY_ACCEPTED"}),
    )
    assert any_of("G08_FULL_USER_ACCEPTED", "G12_RESUMPTION_ONLY_ACCEPTED").required(CONTEXT) == (
        frozenset()
    )


def test_all_of_multiplies_alternatives_of_its_terms() -> None:
    expression = all_of(
        "G09_ACTION_AUTHORIZED",
        any_of("G08_FULL_USER_ACCEPTED", "G12_RESUMPTION_ONLY_ACCEPTED"),
    )
    assert set(expression.alternatives(CONTEXT)) == {
        frozenset({"G08_FULL_USER_ACCEPTED", "G09_ACTION_AUTHORIZED"}),
        frozenset({"G12_RESUMPTION_ONLY_ACCEPTED", "G09_ACTION_AUTHORIZED"}),
    }
    assert expression.required(CONTEXT) == frozenset({"G09_ACTION_AUTHORIZED"})


def test_when_demands_nothing_unless_its_condition_holds() -> None:
    """A false condition yields one empty alternative, never a skipped remainder."""
    conditional = when(BEFORE_PLANNING, "G13_REPEAT_GATES_COMPLETE")
    before = ResolutionContext(planning_entered=False)
    after = ResolutionContext(planning_entered=True)

    assert conditional.alternatives(before) == (frozenset({"G13_REPEAT_GATES_COMPLETE"}),)
    assert conditional.alternatives(after) == (frozenset(),)
    # Combined with a standing guard, a false condition still demands that guard.
    combined = all_of("G07_SYSTEM_ACCEPTED", conditional)
    assert combined.alternatives(after) == (frozenset({"G07_SYSTEM_ACCEPTED"}),)
    assert combined.guard_ids == frozenset({"G07_SYSTEM_ACCEPTED", "G13_REPEAT_GATES_COMPLETE"})

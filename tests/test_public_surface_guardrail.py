"""`SM-APP-01`: no application path writes state outside the command protocols.

`17 v0.4` §3.1 and §7.1 ask for two different things, and the weaker one is easy
to mistake for both:

1. the function that applies an effect bundle is **not** part of the public API;
2. there is **no bypass** anywhere in the code base — no module reaches the
   protected tables directly instead of going through a registered command.

A test that only checks (1) would pass while some process wrote `case_record`
with its own SQL. Both are checked here, and (2) is checked by reading the
sources rather than by importing them, because a bypass that is never imported
in a test run is still a bypass in production.

This is a static guardrail, not a physical guarantee: the database roles and
rules of `14` §5 and §12 are what actually stop a write (T03, T04). What this
adds is the earlier signal — a diff that introduces a bypass fails here first.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "pls"

#: Tables whose rows carry normative case state. Writing them is the business of
#: the state machine and of the ledger it appends through — nothing else.
PROTECTED_TABLES = (
    "case_record",
    "state_transition",
    "event",
    "pre_experiment_dismissal",
    "active_experiment_slot",
    "late_evidence",
    "linked_case",
    "command_receipt",
    "experiment_anchor",
)

#: Modules allowed to write those tables, each with the decision that allows it.
WRITE_ALLOWLIST = {
    "state_machine/__init__.py": "owns the transition protocol (`17 v0.4` §3.3)",
    "state_machine/executive.py": "owns the commit protocols (`17 v0.4` §§3.2–3.7)",
    "state_machine/hold.py": "diagnostic hold and the recovery contour (`17` §3.9, TB-11)",
    "event_ledger/__init__.py": "the append-only ledger boundary (architecture §3.1)",
    "observability/invariant_monitor.py": "monitor's two writes (`PLS-074`, `PLS-076`)",
}

WRITE_STATEMENT = re.compile(
    r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:ONLY\s+)?([a-z_]+)", re.IGNORECASE
)


def _relative(path: Path) -> str:
    return path.relative_to(SRC).as_posix()


def _string_literals(tree: ast.AST) -> list[str]:
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def test_no_module_outside_the_allowlist_writes_a_protected_table() -> None:
    """The bypass check: SQL is read from the sources, not from imports."""
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        relative = _relative(path)
        if relative in WRITE_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for literal in _string_literals(tree):
            for verb, table in WRITE_STATEMENT.findall(literal):
                if table.lower() in PROTECTED_TABLES:
                    offenders.append(f"{relative}: {verb.upper()} {table}")
    assert offenders == [], (
        "these modules write normative state directly instead of going through a"
        " registered command: " + "; ".join(offenders)
    )


def test_every_allowlisted_module_still_exists_and_is_justified() -> None:
    """An allowlist that outlives its files quietly widens itself."""
    for relative, reason in WRITE_ALLOWLIST.items():
        assert (SRC / relative).exists(), relative
        assert reason, relative


def test_the_bundle_applier_is_not_part_of_the_public_surface() -> None:
    """`17 v0.4` §3.1: the low-level commit is not public API.

    The executive module exports the trigger entry point and its refusals, and
    nothing that takes a target state or a guard list.
    """
    from pls.state_machine import executive

    assert "execute_trigger" in executive.__all__
    for private in ("_apply_transition", "_write_dismissal", "_write_creation", "_run"):
        assert private not in executive.__all__
        assert private.startswith("_")


def test_no_module_outside_the_state_machine_imports_the_low_level_commit() -> None:
    """`_apply_transition` is not exported beyond the state machine module."""
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        relative = _relative(path)
        if relative.startswith("state_machine/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "_apply_transition":
                        offenders.append(f"{relative} imports _apply_transition")
            if isinstance(node, ast.Attribute) and node.attr == "_apply_transition":
                offenders.append(f"{relative} reaches _apply_transition by attribute")
    assert offenders == []


def test_the_public_entry_point_takes_no_target_and_no_guards() -> None:
    """The refusal of a caller-supplied target is structural, not conventional."""
    import inspect

    from pls.state_machine.executive import TriggerCommand, execute_trigger

    parameters = set(inspect.signature(execute_trigger).parameters)
    fields = {field.name for field in TriggerCommand.__dataclass_fields__.values()}
    for forbidden in ("to_state", "target", "rule_id", "guards"):
        assert forbidden not in parameters
        assert forbidden not in fields


#: Client libraries that reach other hosts. `psycopg` is absent on purpose: the
#: database is the one thing this system talks to, over the network, by design.
OUTBOUND_CLIENTS = (
    "aiogram",
    "httpx",
    "requests",
    "aiohttp",
    "urllib.request",
    "urllib3",
    "http.client",
    "socket",
    "smtplib",
    "ftplib",
)


def test_no_module_in_src_imports_an_outbound_client() -> None:
    """The pilot's isolation is a property of the code, and here it is checked.

    Saying "no outbound call was found" is weaker than it sounds: `aiogram` is a
    dependency of this project and ships in the image, so the capability is
    present and only the code keeps it unused. This test is what keeps it
    unused — an import of a client library fails here rather than being noticed
    later, in a deployment that was described as unable to reach anything.

    It is not a sandbox. Egress restrictions, where they exist, belong to the
    host; this asserts only that our own code does not reach out.
    """
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                for client in OUTBOUND_CLIENTS:
                    if name == client or name.startswith(f"{client}."):
                        offenders.append(f"{_relative(path)} imports {name}")
    assert offenders == [], "these modules can reach another host: " + "; ".join(offenders)

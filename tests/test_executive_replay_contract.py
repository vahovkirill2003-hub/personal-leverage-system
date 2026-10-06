"""TB-06: a replay is held to the same typed input contract as a first run.

Carried over from PR #18, whose check this is, and adjusted to the consolidated
fix. PR #18 proved the collision first — `command_fingerprint(original) ==
command_fingerprint(malformed)` — and then refused the malformed command by
validating the schema. The fingerprint no longer collides, so the receipt here
is written **under the malformed command's own fingerprint**: that isolates the
schema gate, which is the layer this file is about, from the digest that would
otherwise refuse first. Both layers matter — one keeps identity injective, the
other does not depend on the digest being right.

No database: the only thing read on this path is the receipt, and the fake
connection below is what proves it.
"""

from contextlib import nullcontext
from dataclasses import replace

import pytest

from pls.ids import uuid7
from pls.state_machine.executive import (
    CommandRejected,
    ExecutionResult,
    TriggerCommand,
    command_fingerprint,
    execute_trigger,
)
from pls.state_machine.rules import OutcomeKind


class ReceiptConnection:
    """Only the receipt read is available; any effect or context read fails."""

    def __init__(self, receipt: str) -> None:
        self.receipt = receipt
        self.reads = 0

    def transaction(self):
        return nullcontext()

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params):
        assert query.startswith("SELECT outcome_ref FROM command_receipt")
        self.reads += 1

    def fetchone(self):
        return (self.receipt,)


def _creation_payload(message_ref: object) -> dict[str, object]:
    return {
        "message_ref": message_ref,
        "materials_ref": "synthetic://materials",
        "baseline_ref": "synthetic://baseline",
        "timezone": "UTC",
    }


def _receipt_for(command: TriggerCommand) -> ExecutionResult:
    return ExecutionResult(
        "R01",
        OutcomeKind.STATE_TRANSITION,
        uuid7(),
        uuid7(),
        uuid7(),
        None,
        "INTAKE",
        0,
        1,
        fingerprint=command_fingerprint(command),
    )


@pytest.mark.parametrize("invalid", [123, True, None, uuid7()])
def test_a_replay_is_refused_for_a_payload_the_schema_rejects(invalid: object) -> None:
    """Even when the digest matches, the typed schema still decides.

    The receipt is stamped with the malformed command's own fingerprint, so the
    identity check passes and only the contract can refuse. That is the point:
    a stored outcome is never returned for input the rule's schema would not
    have accepted in the first place.
    """
    malformed = TriggerCommand(
        "CASE_SUBMITTED", "user", "synthetic-type-collision", payload=_creation_payload(invalid)
    )
    connection = ReceiptConnection(_receipt_for(malformed).as_receipt())

    with pytest.raises(CommandRejected, match="message_ref must be str"):
        execute_trigger(connection, malformed)
    assert connection.reads == 1


def test_a_valid_receipt_still_replays_verbatim_on_one_read() -> None:
    """The repeat returns the stored outcome, and reads nothing but the receipt.

    No guard runs and no current state is loaded — the case may have advanced
    since the first execution, and the receipt is what actually happened.
    """
    original = TriggerCommand(
        "CASE_SUBMITTED",
        "user",
        "synthetic-valid-replay",
        payload=_creation_payload("synthetic://message"),
    )
    stored = _receipt_for(original)
    connection = ReceiptConnection(stored.as_receipt())

    assert execute_trigger(connection, original) == replace(stored, replayed=True)
    assert connection.reads == 1


def test_a_digest_from_another_command_is_refused_before_the_outcome_is_returned() -> None:
    """The identity layer, on its own: same key, different command, no answer."""
    original = TriggerCommand(
        "CASE_SUBMITTED",
        "user",
        "synthetic-other-command",
        payload=_creation_payload("synthetic://message"),
    )
    other = replace(original, payload=_creation_payload("synthetic://another-message"))
    connection = ReceiptConnection(_receipt_for(other).as_receipt())

    with pytest.raises(CommandRejected, match="different command"):
        execute_trigger(connection, original)
    assert connection.reads == 1

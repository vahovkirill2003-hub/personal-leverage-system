"""TB-06: replay must enforce the same typed input contract as first execution."""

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


@pytest.mark.parametrize("invalid", [123, True, None, uuid7()])
def test_replay_rejects_a_type_erased_by_the_fingerprint(invalid) -> None:
    payload = {
        "message_ref": str(invalid),
        "materials_ref": "synthetic://materials",
        "baseline_ref": "synthetic://baseline",
        "timezone": "UTC",
    }
    original = TriggerCommand("CASE_SUBMITTED", "user", "synthetic-type-collision", payload=payload)
    malformed = replace(original, payload={**payload, "message_ref": invalid})
    # Establish the actual collision, rather than testing any invalid payload.
    assert command_fingerprint(original) == command_fingerprint(malformed)
    result = ExecutionResult(
        "R01",
        OutcomeKind.STATE_TRANSITION,
        uuid7(),
        uuid7(),
        uuid7(),
        None,
        "INTAKE",
        0,
        1,
        fingerprint=command_fingerprint(original),
    )
    connection = ReceiptConnection(result.as_receipt())
    with pytest.raises(CommandRejected, match="message_ref must be str"):
        execute_trigger(connection, malformed)
    assert connection.reads == 1
    # Valid historical receipts still replay verbatim, without executing guards
    # or loading current state (the case may have advanced since execution).
    replay = execute_trigger(connection, original)
    assert replay == replace(result, replayed=True)
    assert connection.reads == 2

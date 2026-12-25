"""Pure input contracts of the executive API: no database required.

These checks sit in front of every write. A command that is not a command, a
payload the closed schema does not admit, or a fingerprint that collapses two
typed values, must be refused before any case row is read.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from pls.ids import uuid7
from pls.state_machine.context import ResolutionContext
from pls.state_machine.executive import (
    CREATION_SCHEMA,
    DISMISSAL_SCHEMA,
    CommandRejected,
    TriggerCommand,
    command_fingerprint,
)


def test_an_unknown_user_acceptance_mode_is_refused() -> None:
    """The mode is a closed set (`03` §2); a foreign value is not a default."""
    with pytest.raises(ValueError, match="unknown user acceptance mode"):
        ResolutionContext(user_acceptance_mode="SOMETHING_ELSE")


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        (
            dict(trigger_id="CASE_SUBMITTED", actor_type="robot", idempotency_key="k"),
            "unknown actor_type",
        ),
        (
            dict(trigger_id="CASE_SUBMITTED", actor_type="user", idempotency_key=""),
            "idempotency_key is mandatory",
        ),
        (
            dict(
                trigger_id="PRE_EXPERIMENT_DISMISSED",
                actor_type="user",
                idempotency_key="k",
                case_id=uuid7(),
            ),
            "expected_case_version accompanies case_id",
        ),
        (
            dict(
                trigger_id="CASE_SUBMITTED",
                actor_type="user",
                idempotency_key="k",
                expected_case_version=0,
            ),
            "expected_case_version accompanies case_id",
        ),
    ],
)
def test_a_command_that_is_not_a_command_is_refused_at_construction(
    kwargs: dict, fragment: str
) -> None:
    with pytest.raises(CommandRejected, match=fragment):
        TriggerCommand(**kwargs)


def test_a_missing_mandatory_payload_field_rejects_the_whole_input() -> None:
    payload = {
        "message_ref": "synthetic://message",
        "materials_ref": "synthetic://materials",
        "baseline_ref": "synthetic://baseline",
    }
    with pytest.raises(CommandRejected, match="mandatory field timezone is absent"):
        CREATION_SCHEMA.validate(payload, rule_id="R01")


def test_an_optional_payload_field_may_be_omitted() -> None:
    DISMISSAL_SCHEMA.validate(
        {
            "ground": "OUT_OF_DOMAIN",
            "original_request_ref": "synthetic://request/1",
            "reason": "синтетическая причина прекращения",
            "actual_system_time_sec": 42,
        },
        rule_id="R03",
    )


def _fingerprint(**payload: object) -> str:
    return command_fingerprint(
        TriggerCommand(
            trigger_id="CASE_SUBMITTED",
            actor_type="user",
            idempotency_key="k",
            payload=payload,
        )
    )


def test_the_fingerprint_treats_mapping_order_as_irrelevant_and_keeps_nested_types() -> None:
    """Identity is the typed value, not the caller's key order or `str` rendering."""
    left = _fingerprint(meta={"b": 1, "a": [True, None]})
    right = _fingerprint(meta={"a": [True, None], "b": 1})
    collapsed = _fingerprint(meta={"a": ["True", "None"], "b": 1})
    as_tuple = _fingerprint(meta={"a": (True, None), "b": 1})

    assert left == right
    assert left == as_tuple
    assert left != collapsed


def test_the_fingerprint_keeps_uuid_and_datetime_apart_from_their_text() -> None:
    identifier = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    moment = datetime(2026, 9, 9, tzinfo=UTC)

    assert _fingerprint(ref=identifier) != _fingerprint(ref=str(identifier))
    assert _fingerprint(at=moment) != _fingerprint(at=moment.isoformat())
    assert _fingerprint(ref=identifier) == _fingerprint(ref=identifier)
    assert _fingerprint(at=moment) == _fingerprint(at=moment)

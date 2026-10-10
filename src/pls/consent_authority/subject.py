"""The subject of consent for `kind='linked_case'` (`14 v0.5` §3.5.1, `PLS-083`).

`03 v2.2` §16.1 строка 2 requires Кирилл's confirmation for the launch of a
linked case, and `17 v0.6` §4 makes a confirmation a `consent` created by
consuming a `decision_intent`. What this module computes is the one thing that
says **what** he agreed to: the hash over the closed twelve-field subject.

Two rules shape every line here.

**Content, not reference.** Each reference enters the subject as a pair — the
reference and its `sha256` — because hashing an unchanged reference string does
not protect a document swapped behind it.

**No normalisation; refusal instead.** A value outside its canonical form is
rejected and never repaired. Normalising at hashing time while resolving the
original string would let two spellings produce one `subject_hash` and point at
two different storage keys, so the subject that was confirmed and the subject
that is executed would diverge. Every admissible value is ASCII, where NFC and
NFD coincide, so normalisation cannot change an accepted value — step 2 of
§3.5.1 is a check, not a transformation, and anything not in NFC carries a
non-ASCII character and is already refused by step 1.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping

#: `14 v0.5` §7: `{env}/{case_id}/{sha256}/{semantic_name}`, and only these
#: characters. The pattern is deliberately whole-string: a reference that merely
#: *contains* an admissible run is not an admissible reference.
_OBJECT_KEY = re.compile(r"^[A-Za-z0-9._~:/-]+$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

#: `PLS-053`: the four grounds that draw the boundary of a new case.
BOUNDARY_GROUNDS = (
    "baseline_incomparable",
    "decisive_unknown_changed",
    "success_meaning_changed",
    "life_decision_changed",
)

#: `03 v2.2` §16.1: the closed list of relation types a launch may declare.
RELATION_TYPE = re.compile(r"^[a-z][a-z0-9_]*$")

#: The closed twelve fields of `14 v0.5` §3.5.1, each with the only form it
#: accepts. Order here is irrelevant — step 3 sorts by key — but the set is not.
SUBJECT_FIELDS: dict[str, re.Pattern[str] | tuple[str, ...]] = {
    "baseline_difference_ref": _OBJECT_KEY,
    "baseline_difference_sha256": _SHA256,
    "baseline_ref": _OBJECT_KEY,
    "baseline_sha256": _SHA256,
    "boundary_ground": BOUNDARY_GROUNDS,
    "late_evidence_id": _UUID,
    "materials_ref": _OBJECT_KEY,
    "materials_sha256": _SHA256,
    "new_question_ref": _OBJECT_KEY,
    "new_question_sha256": _SHA256,
    "old_case_id": _UUID,
    "relation_type": RELATION_TYPE,
}


class SubjectRejected(ValueError):
    """A subject outside the canonical form. It is refused, never repaired."""


def _check_composition(subject: Mapping[str, object]) -> dict[str, str]:
    """Step 1: the key set is exactly the twelve, and every value fits its form."""
    keys = set(subject)
    expected = set(SUBJECT_FIELDS)
    if keys != expected:
        extra = ", ".join(sorted(keys - expected))
        missing = ", ".join(sorted(expected - keys))
        raise SubjectRejected(
            "the subject of a linked-case consent is a closed list of twelve fields"
            f" (`14 v0.5` §3.5.1){f'; unexpected: {extra}' if extra else ''}"
            f"{f'; missing: {missing}' if missing else ''}"
        )

    checked: dict[str, str] = {}
    for name, form in SUBJECT_FIELDS.items():
        value = subject[name]
        if not isinstance(value, str):
            raise SubjectRejected(
                f"{name} must be a string: every field of the subject is a non-empty"
                f" string of its own form, and {type(value).__name__} is not one"
            )
        if isinstance(form, tuple):
            if value not in form:
                raise SubjectRejected(
                    f"{name} must be one of {', '.join(form)}; {value!r} is not,"
                    " and the list is closed"
                )
        elif not form.fullmatch(value):
            raise SubjectRejected(
                f"{name} does not match its canonical form (`14 v0.5` §3.5.1):"
                f" {value!r} is refused and not corrected"
            )
        checked[name] = value
    return checked


def _check_nfc(checked: Mapping[str, str]) -> None:
    """Step 2: keys and values are in NFC. Checking, never transforming.

    A value not in NFC carries a non-ASCII character and step 1 has already
    refused it, so this step can only ever confirm. It is kept because the
    specification names it, and because it would catch a future field whose
    form admitted anything beyond ASCII before anyone noticed.
    """
    for name, value in checked.items():
        for text, what in ((name, "key"), (value, "value")):
            if unicodedata.normalize("NFC", text) != text:
                raise SubjectRejected(
                    f"the {what} {text!r} is not in NFC; the subject is refused rather"
                    " than normalised, because normalising at hashing time while"
                    " resolving the original string makes the two disagree"
                )


def canonical_subject(subject: Mapping[str, object]) -> bytes:
    """Steps 1–4: the exact bytes `subject_hash` is taken over.

    Returned rather than hidden because these are the same bytes that go into
    `subject_refs`: what is hashed, what is stored and what a reference resolves
    through are one and the same (`14 v0.5` §3.5.1).
    """
    checked = _check_composition(subject)
    _check_nfc(checked)
    return json.dumps(
        {name: checked[name] for name in sorted(checked)},  # step 3: by code point
        ensure_ascii=False,  # step 4: UTF-8; no non-ASCII can be present by now
        separators=(",", ":"),
    ).encode("utf-8")


def subject_hash(subject: Mapping[str, object]) -> str:
    """Step 5: SHA-256 of the canonical bytes, lowercase hex."""
    return hashlib.sha256(canonical_subject(subject)).hexdigest()

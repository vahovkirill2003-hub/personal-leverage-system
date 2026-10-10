"""Consent/Authority Engine — issue a decision intent, consume it once (TB-09).

`17 v0.6` §4: an intent is issued only for a decision moment, and consume runs
by the protocol of architecture §8.3 — every transport and domain guard
re-checked **in the same transaction** that creates the consent. This module is
the domain half of that sentence. The transport half — webhook secret,
allowlisted account, private chat — belongs to the Telegram adapter (TB-14…17)
and is deliberately absent here rather than stubbed: a guard that returns
`True` because nobody implemented it is worse than a guard that does not exist.

What the domain half owes, and what is therefore here:

* **the token never leaves in clear.** The caller gets it once, from
  `issue_decision_intent`; the row keeps only its SHA-256. Architecture §8.3:
  the token has a TTL, one-time CAS, is never logged and is redacted in traces.
* **one consume, ever.** `pending → consumed` is a compare-and-set on the row,
  taken under `SELECT … FOR UPDATE`, and the consent is written in the same
  transaction. A second press returns the first outcome and writes nothing —
  architecture §8.4, row 1.
* **the subject is bound.** For `kind='linked_case'` the `subject_hash` of
  `14 v0.5` §3.5.1 is recomputed from the stored `subject_refs` and must equal
  the column; the consent carries the same value. This is what makes the
  consent say *what* was agreed to rather than only who agreed.
* **the revision that was shown is still the revision.** `revision_id` and
  `content_hash` are re-checked against the case before the consent is created
  (`19` §1.3), and a stale revision supersedes the intent instead of consuming
  it — architecture §8.4, row 2.

Authority grants and expense requests (`GrantAuthority` / `RequestExpense`)
build on this module and live in `authority.py`; the workload ledger of
`PLS-008` is in `workload.py`. Batch consents for the pre-listed free actions
of `PLS-023` are still absent — they need a package record no accepted schema
carries.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import psycopg

from pls.consent_authority.subject import subject_hash
from pls.ids import uuid7

__all__ = [
    "ConsentOutcome",
    "DecisionIntentRejected",
    "IntentNotPending",
    "IssuedIntent",
    "consume_decision_intent",
    "issue_decision_intent",
    "token_hash",
]

#: Architecture §8.3: a short opaque reference. 32 bytes of `secrets` is 256
#: bits of entropy — a leaked reference is useless without the Telegram identity
#: and chat checks and every server-side guard, and guessing one is not a path.
_TOKEN_BYTES = 32

#: `14 v0.5` §3.5: the closed list of kinds. Only `linked_case` has a defined
#: subject (`PLS-083`); the others are listed so an unknown kind is refused here
#: rather than by the database at the end of the transaction.
KINDS = (
    "UA",
    "action",
    "expense",
    "gap",
    "extra_time",
    "review_stop",
    "closure_obligation",
    "decision_update",
    "linked_case",
)

#: The kind whose subject `PLS-083` defines. Named rather than inlined, because
#: every check that depends on it has to be findable from one place.
SUBJECT_BOUND_KINDS = ("linked_case",)


class DecisionIntentRejected(ValueError):
    """The intent cannot be issued, or the consume cannot proceed.

    Nothing is written when this is raised: both entry points do their checks
    before the first INSERT or UPDATE of their transaction.
    """


class IntentNotPending(DecisionIntentRejected):
    """The intent is not `pending`, and the reason decides what the caller sees.

    Architecture §8.4 gives the outcomes: a repeat returns the stored result
    (handled by `consume_decision_intent` itself, which does not raise), while
    `expired` and `superseded` are no-ops that must not create a consent.
    """


def token_hash(token: str) -> str:
    """What the row stores. The token itself is never persisted (§8.3)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IssuedIntent:
    """The result of issuing. `token` is returned once and never stored."""

    intent_id: UUID
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class ConsentOutcome:
    """What a consume produced, and what a repeat returns verbatim."""

    consent_id: UUID
    intent_id: UUID
    case_id: UUID
    kind: str
    subject_hash: str | None
    replayed: bool = False


def _json(value: object) -> str:
    """Compact JSON for a `jsonb` column. Canonical form is `subject.py`'s job."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _scalar(cursor: psycopg.Cursor, sql: str, params: tuple[object, ...]) -> object | None:
    cursor.execute(sql, params)
    row = cursor.fetchone()
    return None if row is None else row[0]


def issue_decision_intent(
    connection: psycopg.Connection,
    *,
    case_id: UUID,
    kind: str,
    subject_refs: dict[str, object],
    shown_risks_ref: str,
    allowed_responses: list[str],
    idempotency_key: str,
    ttl: timedelta = timedelta(hours=24),
    revision_id: UUID | None = None,
    content_hash: str | None = None,
    amount: Decimal | None = None,
    currency: str | None = None,
    purpose: str | None = None,
) -> IssuedIntent:
    """Issue one intent for one decision moment, and return its token once.

    `shown_risks_ref` is mandatory because `11 v1.1` §8.6 requires the decision
    summary to show the subject of the decision, and `19` §1.3 re-checks what
    was shown at consume. Its *content* — that the late answer, the new
    question and the new baseline itself were presented — is the issuing
    caller's obligation under `14 v0.5` §3.5.1, and this function cannot verify
    it: it holds a reference, not the message. What it does enforce is that the
    reference exists, so the trace cannot be omitted.
    """
    if kind not in KINDS:
        raise DecisionIntentRejected(
            f"unknown kind {kind!r}; `14 v0.5` §3.5 closes the list: {', '.join(KINDS)}"
        )
    if not shown_risks_ref:
        raise DecisionIntentRejected(
            "shown_risks_ref is mandatory: `11 v1.1` §8.6 requires the decision summary"
            " to show the subject of the decision, and `19` §1.3 re-checks it at consume"
        )
    if not allowed_responses:
        raise DecisionIntentRejected(
            "allowed_responses is empty: an intent with no admissible answer is a"
            " question nobody can answer"
        )

    digest: str | None = None
    if kind in SUBJECT_BOUND_KINDS:
        # Refused here, before anything is written, and by the same function the
        # consume will use — one definition of the subject, not two.
        digest = subject_hash(subject_refs)
        if revision_id is None or content_hash is None:
            # `14 v0.5` §3.5.1: for this kind `consent.revision_id` is the old
            # case's `current_revision_id` at issue, and «Если
            # `current_revision_id` пуст, выпуск intent отклоняется: подстановка
            # значения в `NOT NULL` колонку сделала бы привязку фиктивной».
            # `consent.revision_id` is NOT NULL in the schema, so a consume
            # would fail at the end of its transaction instead — the refusal
            # belongs at issue, where the caller can still do something about it.
            raise DecisionIntentRejected(
                "a linked-case intent needs the revision it is shown against:"
                " `14 v0.5` §3.5.1 binds `consent.revision_id` to the old case's"
                " current revision and refuses issuing when the case has none,"
                " because substituting a value into a NOT NULL column would make"
                " the binding fictitious"
            )
    elif subject_refs:
        raise DecisionIntentRejected(
            f"kind {kind!r} has no defined subject, so `subject_refs` cannot be bound"
            " to one: `PLS-083` defines the subject for 'linked_case' and for no other"
            " kind, and hashing an undefined subject would invent it"
        )

    # `14 v0.5` §3 carries this as a CHECK on `decision_intent`; refusing here
    # keeps the two halves of one question together. `kind='expense'` is the
    # only kind with a money field, and `17 v0.6` §4 says why the implication
    # runs both ways: a consent that is not about money «никогда не содержит
    # денежного поля», so money on another kind would make `GrantAuthority`
    # read a confirmation of terms nobody was asked about.
    money = (amount, currency, purpose)
    if kind == "expense":
        if any(part is None for part in money):
            raise DecisionIntentRejected(
                "an expense intent carries the amount, the currency and the purpose:"
                " `03 v2.3` §5 has `G10_EXPENSE_AUTHORIZED` confirm those terms"
                " individually, and an unstated term is not confirmed by answering 'yes'"
            )
    elif any(part is not None for part in money):
        raise DecisionIntentRejected(
            f"kind {kind!r} carries no money field (`17 v0.6` §4), so amount, currency"
            " and purpose cannot be set on it"
        )

    intent_id = uuid7()
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO decision_intent
                  (id, token_hash, idempotency_key, case_id, revision_id, content_hash,
                   subject_hash, kind, subject_refs, shown_risks_ref, allowed_responses,
                   amount, currency, purpose, expires_at, nonce)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb,
                        %s, %s, %s, now() + %s, %s)
                RETURNING expires_at
                """,
                (
                    intent_id,
                    token_hash(token),
                    idempotency_key,
                    case_id,
                    revision_id,
                    content_hash,
                    digest,
                    kind,
                    _json(subject_refs),
                    shown_risks_ref,
                    _json(allowed_responses),
                    amount,
                    currency,
                    purpose,
                    ttl,
                    secrets.token_hex(16),
                ),
            )
            expires_at = cursor.fetchone()[0]  # type: ignore[index]
    return IssuedIntent(intent_id=intent_id, token=token, expires_at=expires_at)


def consume_decision_intent(connection: psycopg.Connection, token: str) -> ConsentOutcome:
    """Consume one intent and create its consent, both in one transaction.

    The order is the protocol's (`19` §1.3): find by `token_hash`, check expiry,
    re-check the revision and the subject, CAS `pending → consumed`, create the
    consent. A repeat returns the stored outcome and writes nothing.

    Two refusals are not plain refusals: architecture §8.4 marks an intent
    `expired` when its TTL has passed and `superseded` when the case has moved
    to a newer revision, and both marks have to **survive** the refusal. They
    are therefore written and committed inside the transaction, and the error is
    raised after it closes — raising inside would roll the mark back and leave a
    dead intent sitting at `pending` forever.

    Transport guards — webhook secret, allowlisted account, private chat — are
    re-checked by the adapter **before** this call (architecture §8.3). They are
    not here and are not simulated here.
    """
    refusal: str | None = None
    outcome: ConsentOutcome | None = None

    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, case_id, revision_id, content_hash, subject_hash, kind,
                       subject_refs, shown_risks_ref, status, expires_at <= now()
                FROM decision_intent
                WHERE token_hash = %s
                FOR UPDATE
                """,
                (token_hash(token),),
            )
            row = cursor.fetchone()
            if row is None:
                # No intent, no decision. A free-text "yes" is not a confirmation
                # either (architecture §8.4, row 7): there is nothing to bind it to.
                raise DecisionIntentRejected(
                    "no intent matches this token; a reference that resolves to nothing"
                    " is not a confirmation"
                )
            (
                intent_id,
                case_id,
                revision_id,
                content_hash,
                stored_subject_hash,
                kind,
                subject_refs,
                shown_risks_ref,
                status,
                expired,
            ) = row

            if status == "consumed":
                return _replay(cursor, intent_id)
            if status != "pending":
                raise IntentNotPending(
                    f"intent {intent_id} is {status}: architecture §8.4 makes this a"
                    " no-op, not a second consent"
                )

            if expired:
                _mark(cursor, intent_id, "expired")
                refusal = (
                    f"intent {intent_id} expired before it was consumed; Telegram"
                    " delivery time does not replace server time (architecture §8.4)"
                )
            elif stale := _revision_moved_on(cursor, case_id, revision_id, content_hash):
                _mark(cursor, intent_id, "superseded")
                refusal = (
                    f"intent {intent_id} is superseded: {stale}. Architecture §8.4"
                    " supersedes the intent and answers the callback with a no-op"
                    " instead of consuming it"
                )
            else:
                if kind in SUBJECT_BOUND_KINDS:
                    recomputed = subject_hash(subject_refs)
                    if recomputed != stored_subject_hash:
                        raise DecisionIntentRejected(
                            f"the subject of intent {intent_id} does not hash to its"
                            f" stored subject_hash (stored {stored_subject_hash},"
                            f" recomputed {recomputed}): the subject confirmed and the"
                            " subject on record have diverged, and `14 v0.5` §3.5.1"
                            " refuses rather than repairs"
                        )

                # CAS. The row is already locked, so the status test is the guard:
                # a concurrent consume waits here and then finds `consumed`.
                # One UPDATE, not two: `pls_decision_intent_guard` refuses any
                # further transition of a resolved intent, so `outcome_ref` has to
                # be written by the same CAS that resolves it. That is also the
                # right shape — the outcome is part of resolving, not a follow-up.
                consent_id = uuid7()
                cursor.execute(
                    """
                    UPDATE decision_intent
                    SET status = 'consumed', consumed_at = now(), outcome_ref = %s
                    WHERE id = %s AND status = 'pending'
                    """,
                    (str(consent_id), intent_id),
                )
                if cursor.rowcount != 1:  # pragma: no cover - the lock precludes this
                    raise IntentNotPending(f"intent {intent_id} was consumed concurrently")

                cursor.execute(
                    """
                    INSERT INTO consent
                      (id, case_id, decision_intent_id, revision_id, content_hash,
                       subject_hash, subject, shown_risks_ref, decided_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                    """,
                    (
                        consent_id,
                        case_id,
                        intent_id,
                        revision_id,
                        content_hash,
                        stored_subject_hash,
                        kind,
                        shown_risks_ref,
                    ),
                )
                outcome = ConsentOutcome(
                    consent_id=consent_id,
                    intent_id=intent_id,
                    case_id=case_id,
                    kind=kind,
                    subject_hash=stored_subject_hash,
                )

    if refusal is not None:
        raise IntentNotPending(refusal)
    assert outcome is not None  # one of the three branches always sets it
    return outcome


def _mark(cursor: psycopg.Cursor, intent_id: UUID, status: str) -> None:
    """Record that the intent can no longer be consumed, and why.

    Committed with the surrounding transaction rather than rolled back by the
    refusal: an intent that stayed `pending` after its TTL passed would be
    offered again by every later read.
    """
    cursor.execute("UPDATE decision_intent SET status = %s WHERE id = %s", (status, intent_id))


def _replay(cursor: psycopg.Cursor, intent_id: UUID) -> ConsentOutcome:
    """The stored outcome of a consumed intent (architecture §8.4, row 1)."""
    cursor.execute(
        """
        SELECT id, case_id, subject_hash,
               (SELECT kind FROM decision_intent WHERE id = %s)
        FROM consent WHERE decision_intent_id = %s
        """,
        (intent_id, intent_id),
    )
    row = cursor.fetchone()
    if row is None:  # pragma: no cover - consume writes both or neither
        raise DecisionIntentRejected(
            f"intent {intent_id} is consumed but carries no consent; the two are"
            " written in one transaction, so this state cannot arise from this code"
        )
    consent_id, case_id, stored_subject_hash, kind = row
    return ConsentOutcome(
        consent_id=consent_id,
        intent_id=intent_id,
        case_id=case_id,
        kind=kind,
        subject_hash=stored_subject_hash,
        replayed=True,
    )


def _revision_moved_on(
    cursor: psycopg.Cursor,
    case_id: UUID,
    revision_id: UUID | None,
    content_hash: str | None,
) -> str | None:
    """`19` §1.3: is the revision that was shown still the case's revision?

    Returns the reason it is not, or `None` when it still is. When the intent
    carries no revision — the decision moment preceded the first published one —
    there is nothing to compare, and inventing a comparison would be the
    fictitious binding `14 v0.5` §3.5.1 refuses. The intent's own columns are
    nullable for exactly that case, and what binds such a consent is
    `subject_hash`, which is mandatory for `kind='linked_case'`.
    """
    if revision_id is None:
        return None
    current = _scalar(
        cursor, "SELECT current_revision_id FROM case_record WHERE id = %s", (case_id,)
    )
    if current is not None and current != revision_id:
        return f"the case moved to revision {current} after the intent was issued on {revision_id}"
    stored = _scalar(
        cursor, "SELECT content_hash FROM dossier_revision WHERE id = %s", (revision_id,)
    )
    if stored is not None and content_hash is not None and stored != content_hash:
        return f"revision {revision_id} no longer hashes to what was shown"
    return None

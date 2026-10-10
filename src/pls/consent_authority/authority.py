"""Authority grants and expense requests — `GrantAuthority` / `RequestExpense` (TB-09).

`17 v0.6` §1.2 gives both commands one precondition each over and above the
guards of `03`: the consent is **exact-bound**, and the expense fields are
**complete**. §4 says what exact-bound costs: «Grant scope immutable; изменение
любого параметра расхода/действия инвалидирует старый intent/grant и требует
нового цикла. Пакетные consents допускаются только для заранее перечисленных
бесплатных действий (`PLS-023`) и никогда не содержат денежного поля.»

Three consequences shape this module.

* **The scope is read, never passed.** A grant's `case_id` and its whole scope
  come from its consent and that consent's intent; an expense's case comes from
  its grant. A caller that could name the terms could name terms nobody
  confirmed, and the composite FK would not notice:
  `expense → authority_grant(id, consent_id)` binds the expense to the grant's
  consent, not to anybody's idea of what was agreed.
* **Only a defined subject grounds authority.** `G10` requires the amount, the
  purpose and the risk to have been confirmed individually (`03 v2.3` §5), and
  an expense intent carries those fields field by field — so `kind='expense'`
  is the one kind that grounds a grant. For every other kind the subject of an
  *action* authority has no canonical form: `PLS-083` defines a subject only
  for `kind='linked_case'`, and that subject is the launch of a linked case,
  not a permission to act. Such kinds are refused rather than assembled out of
  caller-supplied `scope_*` parameters, and the action columns of a grant are
  left empty for the same reason.
* **Scope is changed by replacement, not by UPDATE.** `14 v0.5` §3 exposes only
  `status` to UPDATE (the trigger `trg_authority_grant_update` enforces it), so
  the way to change a scope is `invalidate_grant` plus a new cycle. There is
  deliberately no `amend_grant` here.

What is **not** here: the batch consents of `PLS-023`. They need the package
record of pre-listed free actions, which no accepted schema carries yet, and a
batch is not a grant with a flag — `17 v0.6` §4 gives it its own admissibility
condition. Implementing it as "a grant whose scope is a list" would invent that
record. Also absent: the state-machine side. `R30` (`RequestExpense`) and
`R71`–`R74` stay closed routes in `executive.py`; what this module supplies is
the authoritative register those contracts will read, which is what `03 v2.3`
§10.2 строка 4 calls «записи полномочий».
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import psycopg

from pls.ids import uuid7

__all__ = [
    "AuthorityRejected",
    "ExpenseRejected",
    "GRANT_STATUSES",
    "GrantedAuthority",
    "RequestedExpense",
    "grant_authority",
    "invalidate_grant",
    "request_expense",
]

#: `14 v0.5` §3: the closed status list of `authority_grant`. `active` is the
#: only one a grant is created in; the other three are the ways it stops.
GRANT_STATUSES = ("active", "consumed", "revoked", "inapplicable")

#: The statuses `invalidate_grant` may move an active grant to. `active` is
#: excluded because re-activating a spent grant would reuse a confirmation.
TERMINAL_GRANT_STATUSES = ("consumed", "revoked", "inapplicable")


class AuthorityRejected(ValueError):
    """The grant cannot be created or moved. Nothing is written."""


class ExpenseRejected(ValueError):
    """The expense cannot be requested. Nothing is written."""


@dataclass(frozen=True)
class GrantedAuthority:
    """One `authority_grant` row, as created."""

    grant_id: UUID
    case_id: UUID
    consent_id: UUID
    scope_amount: Decimal | None
    scope_currency: str | None
    scope_purpose: str | None
    valid_until: datetime | None
    replayed: bool = False


@dataclass(frozen=True)
class RequestedExpense:
    """One `expense` row, as created, with the grant it rests on."""

    expense_id: UUID
    case_id: UUID
    grant_id: UUID
    consent_id: UUID
    amount: Decimal
    currency: str


def _consent_terms(cursor: psycopg.Cursor, consent_id: UUID) -> tuple:
    cursor.execute(
        """
        SELECT c.case_id, c.revoked_by_consent_id, i.kind, i.amount, i.currency, i.purpose
        FROM consent c JOIN decision_intent i ON i.id = c.decision_intent_id
        WHERE c.id = %s
        """,
        (consent_id,),
    )
    row = cursor.fetchone()
    if row is None:
        raise AuthorityRejected(
            f"no consent {consent_id}: a grant rests on a confirmation that exists,"
            " and an id is not one"
        )
    return row


def grant_authority(
    connection: psycopg.Connection,
    *,
    consent_id: UUID,
    valid_until: datetime | None = None,
) -> GrantedAuthority:
    """Create one grant from one consent, with the scope that consent confirmed.

    The scope is **read**, not passed. `17 v0.6` §1.2 asks that the consent be
    exact-bound, and a caller that could name the terms could name terms nobody
    confirmed: a `scope_action_ref`, a `scope_addressee` or a `scope_data`
    supplied here would be authority invented at the call site and then read
    back later as if it had been agreed. So the money triple comes from the
    consent's own intent — the only record of what the question was — and the
    action dimensions are left empty, because no accepted record confirms them.
    `G09_ACTION_AUTHORIZED` stays with TB-09 and unimplemented for the same
    reason.

    Only `kind='expense'` grounds a grant. That is not a narrowing choice but
    the extent of the defined subjects: the money triple is confirmed field by
    field on the intent, while for every other kind the subject of an *action*
    authority has no canonical form at all (`PLS-083` defines a subject for
    `kind='linked_case'` and for nothing else, and that subject is the launch
    of a linked case, not a permission to act). An undefined kind of authority
    is refused rather than assembled out of whatever the caller passed.

    `valid_until` is the one caller-supplied field. It can only narrow the
    authority — an expiry withholds, it never adds — so it cannot turn into a
    permission nobody gave. Two calls that disagree about it are a conflict,
    not a repeat.
    """
    with connection.transaction():
        with connection.cursor() as cursor:
            # The serialisation point: the consent row, locked before anything
            # is read about it. `consent` is append-only, so this lock contends
            # with nothing except another `grant_authority` on the same
            # confirmation — which is exactly the race to serialise. The second
            # caller waits here, and then sees the first caller's grant through
            # the idempotency check below instead of inserting a second one.
            # No new schema constraint is needed for that; a `UNIQUE
            # (consent_id)` would additionally bind hand-written SQL, and
            # whether to add one stays a schema question.
            cursor.execute("SELECT 1 FROM consent WHERE id = %s FOR UPDATE", (consent_id,))
            if cursor.fetchone() is None:
                raise AuthorityRejected(
                    f"no consent {consent_id}: a grant rests on a confirmation that"
                    " exists, and an id is not one"
                )

            case_id, revoked_by, kind, amount, currency, purpose = _consent_terms(
                cursor, consent_id
            )
            if revoked_by is not None:
                raise AuthorityRejected(
                    f"consent {consent_id} was revoked by {revoked_by}; a revoked"
                    " confirmation cannot be the ground of new authority"
                )
            if kind != "expense":
                raise AuthorityRejected(
                    f"consent {consent_id} is of kind {kind!r}, and no accepted record"
                    " says what authority that confirms. Only an expense intent carries"
                    " its subject field by field (amount, currency, purpose), so only"
                    " `kind='expense'` grounds a grant; the subject of an action"
                    " authority has no canonical form yet and `PLS-083` defines one only"
                    " for 'linked_case' — the launch of a linked case, not a permission"
                    " to act. Assembling a scope from the caller's own parameters would"
                    " invent the authority it then records"
                )

            # T06 (`22` §1): a repeat creates no second domain effect. The
            # consent is the key — `17 v0.6` §4 makes a changed parameter a new
            # cycle, which is a new intent and a new consent, so two grants on
            # one confirmation would be two authorities where one was given.
            cursor.execute(
                "SELECT id, valid_until FROM authority_grant WHERE consent_id = %s",
                (consent_id,),
            )
            existing = cursor.fetchone()
            if existing is not None:
                if existing[1] != valid_until:
                    raise AuthorityRejected(
                        f"consent {consent_id} already grounds grant {existing[0]}, valid"
                        f" until {existing[1]}, and this call asks for {valid_until};"
                        " `17 v0.6` §4 makes a changed parameter a new cycle — a new"
                        " intent and a new consent — not a second grant on the same"
                        " confirmation"
                    )
                return GrantedAuthority(
                    grant_id=existing[0],
                    case_id=case_id,
                    consent_id=consent_id,
                    scope_amount=amount,
                    scope_currency=currency,
                    scope_purpose=purpose,
                    valid_until=valid_until,
                    replayed=True,
                )

            grant_id = uuid7()
            cursor.execute(
                """
                INSERT INTO authority_grant
                  (id, case_id, consent_id, scope_action_ref, scope_data, scope_addressee,
                   scope_amount, scope_currency, scope_purpose, valid_until, status)
                VALUES (%s, %s, %s, NULL, '{}'::jsonb, NULL, %s, %s, %s, %s, 'active')
                """,
                (grant_id, case_id, consent_id, amount, currency, purpose, valid_until),
            )
    return GrantedAuthority(
        grant_id=grant_id,
        case_id=case_id,
        consent_id=consent_id,
        scope_amount=amount,
        scope_currency=currency,
        scope_purpose=purpose,
        valid_until=valid_until,
    )


def invalidate_grant(connection: psycopg.Connection, grant_id: UUID, *, status: str) -> None:
    """Move an active grant to one of its three terminal statuses.

    This is the only mutation a grant admits (`14 v0.5` §3, immutable columns),
    and it is one-way: a spent or revoked grant is not reactivated, because the
    confirmation behind it was spent or withdrawn with it. A changed parameter
    is a new cycle, per `17 v0.6` §4, not a status move back to `active`.

    The conditional UPDATE takes the same row lock `request_expense` holds, so
    the two cannot interleave: an invalidation that commits first makes the
    expense refuse, and one that arrives second finds the grant it is revoking
    unchanged in status and revokes it, the recorded expense standing.
    """
    if status not in TERMINAL_GRANT_STATUSES:
        raise AuthorityRejected(
            f"status {status!r} is not one of {', '.join(TERMINAL_GRANT_STATUSES)}:"
            " a grant is created active and moves out of it, never back into it"
        )
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE authority_grant SET status = %s WHERE id = %s AND status = 'active'",
                (status, grant_id),
            )
            if cursor.rowcount != 1:
                cursor.execute("SELECT status FROM authority_grant WHERE id = %s", (grant_id,))
                row = cursor.fetchone()
                found = "no such grant" if row is None else f"already {row[0]}"
                raise AuthorityRejected(f"grant {grant_id} cannot be moved to {status}: {found}")


def request_expense(
    connection: psycopg.Connection,
    *,
    grant_id: UUID,
    request_amount: Decimal,
    request_currency: str,
    request_purpose: str,
    request_action_ref: str,
    request_risk: str,
    request_term: str,
) -> RequestedExpense:
    """Record one expense against one active grant, once.

    The precondition of `17 v0.6` §1.2 is "expense fields complete", and all
    seven are refused empty here rather than at the end of the transaction: a
    `request_risk` of `''` passes `NOT NULL` and makes `G10`'s risk limb
    vacuous, which is the one failure mode the column type cannot catch.

    One-time is the database's: `expense.consent_id` is UNIQUE, so the second
    expense on the same confirmation is refused by PostgreSQL, not by this
    function — invariant I9 holds against a worker writing SQL by hand (T04).

    The grant row is taken `FOR UPDATE`, which is what keeps this from racing
    `invalidate_grant`. Without the lock both could read `active` and the
    expense could land after the revocation committed; with it the two
    serialise, and whichever runs second sees the other's result — a revoked
    grant authorises nothing, and an expense already recorded is not undone by
    a later revocation (the grant is spent, which is what `consumed` is for).
    """
    fields = {
        "request_currency": request_currency,
        "request_purpose": request_purpose,
        "request_action_ref": request_action_ref,
        "request_risk": request_risk,
        "request_term": request_term,
    }
    for name, value in fields.items():
        if not value or not value.strip():
            raise ExpenseRejected(
                f"{name} is empty: `17 v0.6` §1.2 requires the expense fields to be"
                " complete, and a blank that satisfies NOT NULL satisfies nothing else"
            )
    if request_amount < 0:
        raise ExpenseRejected(f"request_amount {request_amount} is negative")

    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT g.case_id, g.consent_id, g.status, g.scope_amount, g.scope_currency,
                       g.scope_purpose, g.valid_until, c.revoked_by_consent_id
                FROM authority_grant g JOIN consent c ON c.id = g.consent_id
                WHERE g.id = %s
                FOR UPDATE OF g
                """,
                (grant_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise ExpenseRejected(f"no grant {grant_id}: an expense needs its authorisation")
            (
                case_id,
                consent_id,
                status,
                scope_amount,
                scope_currency,
                scope_purpose,
                valid_until,
                revoked_by,
            ) = row

            if status != "active":
                raise ExpenseRejected(f"grant {grant_id} is {status}, not active")
            if revoked_by is not None:
                raise ExpenseRejected(
                    f"the consent behind grant {grant_id} was revoked by {revoked_by}"
                )
            if scope_amount is None:
                raise ExpenseRejected(
                    f"grant {grant_id} carries no money scope, so it authorises no expense:"
                    " `G10_EXPENSE_AUTHORIZED` wants this amount confirmed, not some"
                    " authority held elsewhere in the case"
                )
            if (Decimal(request_amount), request_currency, request_purpose) != (
                Decimal(scope_amount),
                scope_currency,
                scope_purpose,
            ):
                raise ExpenseRejected(
                    f"the expense {request_amount} {request_currency} for {request_purpose!r}"
                    f" is outside the scope confirmed by grant {grant_id} ({scope_amount}"
                    f" {scope_currency} for {scope_purpose!r}); `PLS-009` confirms every"
                    " expense individually, so a near miss is an unauthorised expense"
                )
            expired = False
            if valid_until is not None:
                cursor.execute("SELECT now() > %s", (valid_until,))
                expired = bool(cursor.fetchone()[0])
            if expired:
                raise ExpenseRejected(
                    f"grant {grant_id} was valid until {valid_until} by server time;"
                    " a late request is a request without authority"
                )

            expense_id = uuid7()
            cursor.execute(
                """
                INSERT INTO expense
                  (id, case_id, request_amount, request_currency, request_purpose,
                   request_action_ref, request_risk, request_term, authorization_grant_id,
                   consent_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    expense_id,
                    case_id,
                    request_amount,
                    request_currency,
                    request_purpose,
                    request_action_ref,
                    request_risk,
                    request_term,
                    grant_id,
                    consent_id,
                ),
            )
    return RequestedExpense(
        expense_id=expense_id,
        case_id=case_id,
        grant_id=grant_id,
        consent_id=consent_id,
        amount=Decimal(request_amount),
        currency=request_currency,
    )

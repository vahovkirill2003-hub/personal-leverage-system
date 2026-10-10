"""TB-09, T03: the schema enforces the subject of consent of `PLS-083`.

`14 v0.5` §19 names four schema changes and §5 пп. 16–17 turn two of them into
invariants of the database rather than checks of the application. What is
asserted here is the refusal: the obligations hold because PostgreSQL rejects
the row, so a worker writing SQL by hand cannot get past them either (T04's
premise). The one obligation that is *not* here — that the late answer belong
to the old case — is cross-table, is not expressible as a constraint, and
belongs to the protocol `17 v0.6` §3.6 and its own test (appendix A).

Every value is synthetic (`22` §0.3).
"""

from __future__ import annotations

import os
from uuid import UUID

import psycopg
import pytest

from pls.ids import uuid7

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the PLS-083 schema tests",
)

HASH = "a" * 64


@pytest.fixture()
def db(migrated_database: str) -> psycopg.Connection:
    """Autocommit: a rejected statement must be rejected on its own."""
    connection = psycopg.connect(migrated_database, autocommit=True)
    yield connection
    connection.close()


def _case(db: psycopg.Connection) -> UUID:
    case_id = uuid7()
    db.execute(
        "INSERT INTO case_record (id, current_state, case_version, depth_level, timezone)"
        " VALUES (%s, 'CLOSED_NOT_COUNTED', 1, 'std', 'UTC')",
        (case_id,),
    )
    return case_id


def _intent(db: psycopg.Connection, case_id: UUID, *, kind: str, subject_hash: str | None) -> UUID:
    """One intent. `kind='expense'` carries its own three mandatory fields.

    That CHECK predates `PLS-083` and is untouched by it; filling the fields
    here is what keeps this helper honest about the other kinds' contracts.
    """
    intent_id = uuid7()
    expense = kind == "expense"
    db.execute(
        """
        INSERT INTO decision_intent
          (id, token_hash, idempotency_key, case_id, kind, subject_refs, shown_risks_ref,
           allowed_responses, expires_at, nonce, subject_hash, amount, currency, purpose)
        VALUES (%s, %s, %s, %s, %s, '{}'::jsonb, 'synthetic://shown/1', '[]'::jsonb,
                now() + interval '1 hour', %s, %s, %s, %s, %s)
        """,
        (
            intent_id,
            f"{uuid7().hex}{uuid7().hex}",
            f"idem-{intent_id}",
            case_id,
            kind,
            uuid7().hex,
            subject_hash,
            100 if expense else None,
            "RUB" if expense else None,
            "синтетическая цель" if expense else None,
        ),
    )
    return intent_id


def _revision(db: psycopg.Connection, case_id: UUID) -> tuple[UUID, str]:
    """A published revision, because `consent` has a composite FK onto it.

    `(revision_id, content_hash)` references `dossier_revision`, so the revision
    a consent is bound to has to exist. That constraint predates `PLS-083` and
    is why `revision_id` keeps meaning "the revision that was shown" (§19 row 2).
    """
    dossier_id, revision_id = uuid7(), uuid7()
    content_hash = f"{uuid7().hex}{uuid7().hex}"
    db.execute("INSERT INTO dossier (id, case_id) VALUES (%s, %s)", (dossier_id, case_id))
    db.execute(
        """
        INSERT INTO dossier_revision
          (id, dossier_id, revision_number, content_hash, materiality, published_at)
        VALUES (%s, %s, 1, %s, 'material', now())
        """,
        (revision_id, dossier_id, content_hash),
    )
    return revision_id, content_hash


def _consent(db: psycopg.Connection, case_id: UUID, intent_id: UUID, *, subject_hash: str) -> UUID:
    consent_id = uuid7()
    revision_id, content_hash = _revision(db, case_id)
    db.execute(
        """
        INSERT INTO consent
          (id, case_id, decision_intent_id, revision_id, content_hash, subject, shown_risks_ref,
           decided_at, subject_hash)
        VALUES (%s, %s, %s, %s, %s, 'синтетический предмет', 'synthetic://shown/1', now(), %s)
        """,
        (consent_id, case_id, intent_id, revision_id, content_hash, subject_hash),
    )
    return consent_id


def _late_evidence(db: psycopg.Connection, case_id: UUID) -> UUID:
    evidence_id, late_id = uuid7(), uuid7()
    db.execute(
        "INSERT INTO evidence (id, case_id, provenance, source, captured_at, content_hash,"
        " strength, rationale) VALUES (%s, %s, 'внешний ответ', 'synthetic://source/1', now(),"
        " %s, 'умеренное', 'синтетическое обоснование')",
        (evidence_id, case_id, HASH),
    )
    db.execute(
        "INSERT INTO late_evidence (id, terminal_case_id, evidence_id) VALUES (%s, %s, %s)",
        (late_id, case_id, evidence_id),
    )
    return late_id


def _launch(
    db: psycopg.Connection,
    old_case: UUID,
    new_case: UUID,
    consent_id: UUID,
    late_evidence_id: UUID,
) -> None:
    db.execute(
        """
        INSERT INTO linked_case
          (id, old_case_id, new_case_id, relation_type, old_question_ref, new_question_ref,
           baseline_difference_ref, consent_id, late_evidence_id)
        VALUES (%s, %s, %s, 'НОВЫЙ_ВОПРОС', 'synthetic://q/old', 'synthetic://q/new',
                'synthetic://baseline/diff', %s, %s)
        """,
        (uuid7(), old_case, new_case, consent_id, late_evidence_id),
    )


# --- `14 v0.5` §19 rows 1 and 2: the subject travels with intent and consent ---


def test_a_linked_case_intent_without_a_subject_hash_is_refused(db: psycopg.Connection) -> None:
    """§19 row 1: mandatory exactly where `03 v2.2` §16.1 requires a confirmation."""
    case_id = _case(db)
    with pytest.raises(psycopg.errors.CheckViolation) as raised:
        _intent(db, case_id, kind="linked_case", subject_hash=None)
    assert raised.value.diag.constraint_name == "ck_intent_subject_hash_required"


@pytest.mark.parametrize("kind", ["expense", "UA", "decision_update"])
def test_the_other_kinds_keep_their_contract(db: psycopg.Connection, kind: str) -> None:
    """Nullable is the right default: no subject is defined for the other kinds.

    Demanding a value from them would invent one, and `PLS-083` defines the
    subject for `kind='linked_case'` and for nothing else.
    """
    case_id = _case(db)
    assert _intent(db, case_id, kind=kind, subject_hash=None) is not None


@pytest.mark.parametrize("bad", ["A" * 64, "a" * 63, "a" * 65, "", "z" * 64, f"{HASH} "])
def test_a_subject_hash_outside_the_canonical_form_is_refused(
    db: psycopg.Connection, bad: str
) -> None:
    """§3.5.1: SHA-256 as lowercase hex, and nothing that merely looks like one.

    Uppercase is refused rather than folded: `14 v0.5` §3.5.1 replaces
    normalisation with refusal throughout, because normalising at hashing time
    while using the original value elsewhere makes the two disagree.
    """
    case_id = _case(db)
    for table, constraint in (
        ("decision_intent", "ck_intent_subject_hash_form"),
        ("consent", "ck_consent_subject_hash_form"),
    ):
        with pytest.raises(psycopg.errors.CheckViolation) as raised:
            if table == "decision_intent":
                _intent(db, case_id, kind="linked_case", subject_hash=bad)
            else:
                intent_id = _intent(db, case_id, kind="linked_case", subject_hash=HASH)
                _consent(db, case_id, intent_id, subject_hash=bad)
        assert raised.value.diag.constraint_name == constraint


# --- `14 v0.5` §5 п. 16: one consent justifies one launch -------------------


def test_one_consent_justifies_exactly_one_launch(db: psycopg.Connection) -> None:
    """§5 п. 16: the second launch on the same consent is refused by the database."""
    old_case, first_new, second_new = _case(db), _case(db), _case(db)
    intent_id = _intent(db, old_case, kind="linked_case", subject_hash=HASH)
    consent_id = _consent(db, old_case, intent_id, subject_hash=HASH)
    late_one, late_two = _late_evidence(db, old_case), _late_evidence(db, old_case)

    _launch(db, old_case, first_new, consent_id, late_one)

    with pytest.raises(psycopg.errors.UniqueViolation) as raised:
        _launch(db, old_case, second_new, consent_id, late_two)
    assert raised.value.diag.constraint_name == "uq_linked_case_consent"


def test_a_launch_cannot_name_a_consent_that_does_not_exist(db: psycopg.Connection) -> None:
    """§5 п. 16: the FK, so the reference cannot be conjured by writing an id."""
    old_case, new_case = _case(db), _case(db)
    late_id = _late_evidence(db, old_case)
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as raised:
        _launch(db, old_case, new_case, uuid7(), late_id)
    assert raised.value.diag.constraint_name == "fk_linked_case_consent"


# --- `14 v0.5` §5 п. 17: the launch is tied to a particular late answer -----


def test_a_launch_cannot_name_a_late_answer_that_does_not_exist(
    db: psycopg.Connection,
) -> None:
    """§5 п. 17: the row's existence is the FK's business, its owner is §3.6's."""
    old_case, new_case = _case(db), _case(db)
    intent_id = _intent(db, old_case, kind="linked_case", subject_hash=HASH)
    consent_id = _consent(db, old_case, intent_id, subject_hash=HASH)
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as raised:
        _launch(db, old_case, new_case, consent_id, uuid7())
    assert raised.value.diag.constraint_name == "fk_linked_case_late_evidence"


def test_a_launch_needs_both_references_present(db: psycopg.Connection) -> None:
    """Both columns are NOT NULL: a launch with neither reference is not a launch."""
    old_case, new_case = _case(db), _case(db)
    with pytest.raises(psycopg.errors.NotNullViolation):
        db.execute(
            """
            INSERT INTO linked_case
              (id, old_case_id, new_case_id, relation_type, old_question_ref,
               new_question_ref, baseline_difference_ref)
            VALUES (%s, %s, %s, 'НОВЫЙ_ВОПРОС', 'synthetic://q/old', 'synthetic://q/new',
                    'synthetic://baseline/diff')
            """,
            (uuid7(), old_case, new_case),
        )


def test_a_launch_with_both_references_is_admitted(db: psycopg.Connection) -> None:
    """The positive case, so the refusals above are not refusals of everything."""
    old_case, new_case = _case(db), _case(db)
    intent_id = _intent(db, old_case, kind="linked_case", subject_hash=HASH)
    consent_id = _consent(db, old_case, intent_id, subject_hash=HASH)
    late_id = _late_evidence(db, old_case)

    _launch(db, old_case, new_case, consent_id, late_id)

    row = db.execute(
        "SELECT consent_id, late_evidence_id FROM linked_case WHERE new_case_id = %s",
        (new_case,),
    ).fetchone()
    assert row == (consent_id, late_id)

"""Проверка предложенного DDL из `proposals/pre-experiment-dismissal-confirmation.md`.

Не часть `make test`: требует `PLS_TEST_DATABASE_URL` и права `CREATE DATABASE`,
создаёт собственную одноразовую базу и удаляет её за собой. Продуктовых таблиц
не касается; все значения синтетические.

Каждый сценарий объявляет **ожидаемый** исход. Для отрицательной вставки
ожидание — это имя конкретного ограничения и SQLSTATE: произвольная ошибка БД
работу нужной защиты не доказывает, поэтому «отклонено не тем ограничением»
считается расхождением. Расхождение хотя бы в одном сценарии — ненулевой код
возврата.

Запуск: PLS_TEST_DATABASE_URL=... python -I proposals/checks/pre-experiment-dismissal-ddl-probe.py
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Callable

import psycopg
from psycopg import conninfo, sql

DSN = os.environ.get("PLS_TEST_DATABASE_URL", "")

CHECK_VIOLATION = "23514"
FOREIGN_KEY_VIOLATION = "23503"

OLD_SCHEMA = """
CREATE TABLE decision_intent (id uuid PRIMARY KEY, kind text NOT NULL,
  CONSTRAINT uq_intent_id_kind UNIQUE (id, kind));
CREATE TABLE consent (
  id uuid PRIMARY KEY,
  decision_intent_id uuid NOT NULL UNIQUE,
  kind text NOT NULL,
  chosen_response text NOT NULL
    CHECK (chosen_response IN ('CONTINUE_PREPARATION','NARROW_SCOPE','PROVIDE_DATA',
                               'APPROVE_EXTRA_TIME','DEFER','DISMISS')),
  revision_id uuid, content_hash text,
  CONSTRAINT fk_consent_intent_kind FOREIGN KEY (decision_intent_id, kind)
    REFERENCES decision_intent (id, kind),
  CONSTRAINT uq_consent_id_response UNIQUE (id, chosen_response),
  CONSTRAINT ck_pair CHECK ((revision_id IS NULL) = (content_hash IS NULL)),
  CONSTRAINT ck_exception CHECK (revision_id IS NOT NULL OR kind = 'preparation_dismissal'));
CREATE TABLE pre_experiment_dismissal (
  id uuid PRIMARY KEY,
  consent_id uuid UNIQUE REFERENCES consent (id),
  chosen_response text,
  CONSTRAINT fk_dismissal_consent_response FOREIGN KEY (consent_id, chosen_response)
    REFERENCES consent (id, chosen_response),
  CONSTRAINT ck_dismiss CHECK (consent_id IS NULL OR chosen_response = 'DISMISS'));
"""

NEW_SCHEMA = """
CREATE TABLE decision_intent (id uuid PRIMARY KEY, kind text NOT NULL,
  CONSTRAINT uq_intent_id_kind UNIQUE (id, kind));
CREATE TABLE consent (
  id uuid PRIMARY KEY,
  decision_intent_id uuid NOT NULL UNIQUE,
  kind text NOT NULL,
  chosen_response text,
  revision_id uuid, content_hash text,
  CONSTRAINT fk_consent_intent_kind FOREIGN KEY (decision_intent_id, kind)
    REFERENCES decision_intent (id, kind),
  CONSTRAINT uq_consent_id_response UNIQUE (id, chosen_response),
  CONSTRAINT ck_response_scope
    CHECK ((kind = 'preparation_dismissal') = (chosen_response IS NOT NULL)),
  CONSTRAINT ck_response_tokens
    CHECK (chosen_response IS NULL OR chosen_response IN
      ('CONTINUE_PREPARATION','NARROW_SCOPE','PROVIDE_DATA',
       'APPROVE_EXTRA_TIME','DEFER','DISMISS')),
  CONSTRAINT ck_pair CHECK ((revision_id IS NULL) = (content_hash IS NULL)),
  CONSTRAINT ck_exception CHECK (revision_id IS NOT NULL OR kind = 'preparation_dismissal'));
CREATE TABLE pre_experiment_dismissal (
  id uuid PRIMARY KEY,
  consent_id uuid UNIQUE REFERENCES consent (id),
  chosen_response text,
  CONSTRAINT fk_dismissal_consent_response FOREIGN KEY (consent_id, chosen_response)
    REFERENCES consent (id, chosen_response) MATCH FULL,
  CONSTRAINT ck_response_present CHECK ((consent_id IS NULL) = (chosen_response IS NULL)),
  CONSTRAINT ck_dismiss CHECK (chosen_response IS NULL OR chosen_response = 'DISMISS'));
"""


def _consent(
    cursor: psycopg.Cursor, kind: str, response: str | None, *, revision: bool
) -> uuid.UUID:
    intent_id, consent_id = uuid.uuid4(), uuid.uuid4()
    cursor.execute("INSERT INTO decision_intent (id, kind) VALUES (%s, %s)", (intent_id, kind))
    cursor.execute(
        "INSERT INTO consent (id, decision_intent_id, kind, chosen_response, revision_id,"
        " content_hash) VALUES (%s, %s, %s, %s, %s, %s)",
        (
            consent_id,
            intent_id,
            kind,
            response,
            uuid.uuid4() if revision else None,
            "a" * 64 if revision else None,
        ),
    )
    return consent_id


def _dismissal(cursor: psycopg.Cursor, consent_id: uuid.UUID, response: str | None) -> None:
    cursor.execute(
        "INSERT INTO pre_experiment_dismissal (id, consent_id, chosen_response)"
        " VALUES (%s, %s, %s)",
        (uuid.uuid4(), consent_id, response),
    )


def the_null_hole(cursor: psycopg.Cursor) -> None:
    _dismissal(cursor, _consent(cursor, "preparation_dismissal", "DEFER", revision=False), None)


def a_dismiss_consent(cursor: psycopg.Cursor) -> None:
    _dismissal(
        cursor, _consent(cursor, "preparation_dismissal", "DISMISS", revision=False), "DISMISS"
    )


def claims_dismiss_over_a_defer_consent(cursor: psycopg.Cursor) -> None:
    _dismissal(
        cursor, _consent(cursor, "preparation_dismissal", "DEFER", revision=False), "DISMISS"
    )


def an_expense_consent_as_today(cursor: psycopg.Cursor) -> None:
    _consent(cursor, "expense", None, revision=True)


def an_expense_consent_with_a_response(cursor: psycopg.Cursor) -> None:
    _consent(cursor, "expense", "DISMISS", revision=True)


def an_expense_consent_without_a_revision(cursor: psycopg.Cursor) -> None:
    _consent(cursor, "expense", None, revision=False)


def a_dismissal_consent_without_a_response(cursor: psycopg.Cursor) -> None:
    _consent(cursor, "preparation_dismissal", None, revision=False)


def a_dismissal_consent_half_null(cursor: psycopg.Cursor) -> None:
    intent_id, consent_id = uuid.uuid4(), uuid.uuid4()
    cursor.execute(
        "INSERT INTO decision_intent (id, kind) VALUES (%s, 'preparation_dismissal')", (intent_id,)
    )
    cursor.execute(
        "INSERT INTO consent (id, decision_intent_id, kind, chosen_response, revision_id,"
        " content_hash) VALUES (%s, %s, 'preparation_dismissal', 'DISMISS', %s, NULL)",
        (consent_id, intent_id, uuid.uuid4()),
    )


#: (описание, вставка, ожидаемое ограничение или None, ожидаемый SQLSTATE или None)
Case = tuple[str, Callable[[psycopg.Cursor], None], str | None, str | None]

OLD_CASES: list[Case] = [
    # На прежнем DDL дыра обязана воспроизводиться: если она исчезнет, описание
    # в предложении перестанет соответствовать действительности, и это тоже
    # расхождение.
    ("дыра: consent на DEFER, chosen_response = NULL", the_null_hole, None, None),
]

NEW_CASES: list[Case] = [
    (
        "дыра: consent на DEFER, chosen_response = NULL",
        the_null_hole,
        "ck_response_present",
        CHECK_VIOLATION,
    ),
    ("consent на DISMISS, chosen_response = 'DISMISS'", a_dismiss_consent, None, None),
    (
        "запись заявляет DISMISS, а consent на DEFER",
        claims_dismiss_over_a_defer_consent,
        "fk_dismissal_consent_response",
        FOREIGN_KEY_VIOLATION,
    ),
    (
        "kind='expense', chosen_response = NULL — действующий контракт",
        an_expense_consent_as_today,
        None,
        None,
    ),
    (
        "kind='expense', chosen_response = 'DISMISS'",
        an_expense_consent_with_a_response,
        "ck_response_scope",
        CHECK_VIOLATION,
    ),
    (
        "kind='expense', revision_id = NULL",
        an_expense_consent_without_a_revision,
        "ck_exception",
        CHECK_VIOLATION,
    ),
    (
        "kind='preparation_dismissal' без chosen_response",
        a_dismissal_consent_without_a_response,
        "ck_response_scope",
        CHECK_VIOLATION,
    ),
    (
        "kind='preparation_dismissal', NULL только у content_hash",
        a_dismissal_consent_half_null,
        "ck_pair",
        CHECK_VIOLATION,
    ),
]


def _attempt(connection: psycopg.Connection, case: Case) -> bool:
    label, insert, expected_constraint, expected_sqlstate = case
    try:
        with connection.transaction():
            with connection.cursor() as cursor:
                insert(cursor)
    except psycopg.Error as error:
        constraint = getattr(error.diag, "constraint_name", None)
        sqlstate = getattr(error, "sqlstate", None)
        if expected_constraint is None:
            print(
                f"  РАСХОЖДЕНИЕ  {label}\n      ожидалось: ДОПУЩЕНО"
                f"\n      получено:  ОТКЛОНЕНО [{constraint} / {sqlstate}]"
            )
            return False
        if constraint != expected_constraint or sqlstate != expected_sqlstate:
            print(
                f"  РАСХОЖДЕНИЕ  {label}"
                f"\n      ожидалось: ОТКЛОНЕНО [{expected_constraint} / {expected_sqlstate}]"
                f"\n      получено:  ОТКЛОНЕНО [{constraint} / {sqlstate}]"
            )
            return False
        print(f"  OK  ОТКЛОНЕНО [{constraint} / {sqlstate}]  {label}")
        return True

    if expected_constraint is not None:
        print(
            f"  РАСХОЖДЕНИЕ  {label}"
            f"\n      ожидалось: ОТКЛОНЕНО [{expected_constraint} / {expected_sqlstate}]"
            f"\n      получено:  ДОПУЩЕНО"
        )
        return False
    print(f"  OK  ДОПУЩЕНО  {label}")
    return True


def _run(schema: str, title: str, cases: list[Case]) -> bool:
    name = f"pls_proposal_check_{uuid.uuid4().hex}"
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        target = conninfo.conninfo_to_dict(DSN)
        target["dbname"] = name
        with psycopg.connect(conninfo.make_conninfo(**target)) as connection:
            with connection.cursor() as cursor:
                cursor.execute(schema)
            connection.commit()
            print(title)
            return all([_attempt(connection, case) for case in cases])
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


def main() -> int:
    if not DSN:
        print("PLS_TEST_DATABASE_URL не задан", file=sys.stderr)
        return 2
    old_ok = _run(
        OLD_SCHEMA, "ПРЕЖНИЙ предложенный DDL (дыра обязана воспроизводиться):", OLD_CASES
    )
    new_ok = _run(NEW_SCHEMA, "\nИСПРАВЛЕННЫЙ DDL:", NEW_CASES)
    total = len(OLD_CASES) + len(NEW_CASES)
    if old_ok and new_ok:
        print(f"\nВсе {total} сценариев дали ожидаемый исход.")
        return 0
    print("\nЕсть расхождения с ожидаемыми исходами.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

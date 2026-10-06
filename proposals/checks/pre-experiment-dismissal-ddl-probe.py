"""Проверка предложенного DDL на настоящей PostgreSQL. Синтетика, своя база."""

import os
import uuid

import psycopg
from psycopg import sql

DSN = os.environ["PLS_TEST_DATABASE_URL"]
NAME = f"pls_proposal_check_{uuid.uuid4().hex}"

OLD = """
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

NEW = """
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
  -- ответ существует ровно у согласий этого вида, и только из его перечня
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


def seed(cur, kind, response, rev=True):
    iid, cid = uuid.uuid4(), uuid.uuid4()
    cur.execute("INSERT INTO decision_intent (id, kind) VALUES (%s,%s)", (iid, kind))
    cur.execute(
        "INSERT INTO consent (id, decision_intent_id, kind, chosen_response, revision_id,"
        " content_hash) VALUES (%s,%s,%s,%s,%s,%s)",
        (cid, iid, kind, response, uuid.uuid4() if rev else None, "a" * 64 if rev else None),
    )
    return cid


def attempt(conn, label, fn):
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                fn(cur)
        print(f"  ДОПУЩЕНО  {label}")
        return True
    except psycopg.Error as exc:
        name = getattr(exc.diag, "constraint_name", None) or type(exc).__name__
        print(f"  ОТКЛОНЕНО {label}  [{name}]")
        return False


def run(schema, title, cases):
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(NAME)))
    try:
        target = psycopg.conninfo.conninfo_to_dict(DSN)
        target["dbname"] = NAME
        with psycopg.connect(psycopg.conninfo.make_conninfo(**target)) as conn:
            with conn.cursor() as cur:
                cur.execute(schema)
            conn.commit()
            print(title)
            for label, fn in cases:
                attempt(conn, label, fn)
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(NAME))
            )


def hole(cur):
    cid = seed(cur, "preparation_dismissal", "DEFER", rev=False)
    cur.execute(
        "INSERT INTO pre_experiment_dismissal (id, consent_id, chosen_response)"
        " VALUES (%s,%s,NULL)",
        (uuid.uuid4(), cid),
    )


def good(cur):
    cid = seed(cur, "preparation_dismissal", "DISMISS", rev=False)
    cur.execute(
        "INSERT INTO pre_experiment_dismissal (id, consent_id, chosen_response)"
        " VALUES (%s,%s,'DISMISS')",
        (uuid.uuid4(), cid),
    )


def claims_dismiss_but_consent_defers(cur):
    cid = seed(cur, "preparation_dismissal", "DEFER", rev=False)
    cur.execute(
        "INSERT INTO pre_experiment_dismissal (id, consent_id, chosen_response)"
        " VALUES (%s,%s,'DISMISS')",
        (uuid.uuid4(), cid),
    )


def expense_untouched(cur):
    seed(cur, "expense", None)


def expense_with_response(cur):
    seed(cur, "expense", "DISMISS")


def expense_null_revision(cur):
    seed(cur, "expense", None, rev=False)


def dismissal_without_response(cur):
    seed(cur, "preparation_dismissal", None, rev=False)


def dismissal_half_null(cur):
    iid, cid = uuid.uuid4(), uuid.uuid4()
    cur.execute(
        "INSERT INTO decision_intent (id, kind) VALUES (%s,'preparation_dismissal')", (iid,)
    )
    cur.execute(
        "INSERT INTO consent (id, decision_intent_id, kind, chosen_response, revision_id,"
        " content_hash) VALUES (%s,%s,'preparation_dismissal','DISMISS',%s,NULL)",
        (cid, iid, uuid.uuid4()),
    )


OLD_CASES = [("дыра: consent на DEFER, chosen_response = NULL", hole)]
NEW_CASES = [
    ("дыра: consent на DEFER, chosen_response = NULL", hole),
    ("consent на DISMISS, chosen_response = 'DISMISS'", good),
    ("запись заявляет DISMISS, а consent на DEFER", claims_dismiss_but_consent_defers),
    ("kind='expense', chosen_response = NULL (действующий контракт)", expense_untouched),
    ("kind='expense', chosen_response = 'DISMISS'", expense_with_response),
    ("kind='expense', revision_id = NULL", expense_null_revision),
    ("kind='preparation_dismissal' без chosen_response", dismissal_without_response),
    ("kind='preparation_dismissal', NULL только у content_hash", dismissal_half_null),
]

run(OLD, "ПРЕЖНИЙ предложенный DDL:", OLD_CASES)
run(NEW, "\nИСПРАВЛЕННЫЙ DDL:", NEW_CASES)

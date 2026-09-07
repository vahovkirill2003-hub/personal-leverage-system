"""Admin CLI for the read-only diagnostic view (architecture §13.4, TB-34).

Not a fourth deployable process: architecture §3.1 admits only `web`, `worker`
and `scheduler`. This is an operator tool run by hand from the same image, the
way `21` §4 п. 1 expects — "открыть diagnostic view … НЕ править строки БД".

    python -m pls.processes.diagnostic <case_id>

The connection is opened read-only at the session level in addition to the
read-only transaction the view itself declares. Neither is decoration: the role
an operator connects with may hold write privileges, and this tool must not be
the thing that uses them.
"""

from __future__ import annotations

import os
import sys
from uuid import UUID

import psycopg

from pls.observability.diagnostic_view import CaseNotFound, read_case, render


def main(argv: list[str] | None = None) -> int:
    """Print the §13.4 report for one case; return a shell exit status."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m pls.processes.diagnostic <case_id>", file=sys.stderr)
        return 2

    try:
        case_id = UUID(args[0])
    except ValueError:
        print(f"not a case id: {args[0]}", file=sys.stderr)
        return 2

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2

    connection = psycopg.connect(database_url)
    try:
        connection.read_only = True
        try:
            print(render(read_case(connection, case_id)))
        except CaseNotFound as absent:
            print(str(absent), file=sys.stderr)
            return 1
    finally:
        connection.close()
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())

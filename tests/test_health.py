import asyncio
import os

import psycopg
import pytest
from fastapi import Response, status

from pls import health
from pls.health import ReadinessResult
from pls.processes import web

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")
EXPECTED_HEAD = "0007_monitor_hold_notification"


def test_liveness_has_no_external_dependencies(monkeypatch) -> None:
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("liveness must not check database or other external services")

    monkeypatch.setattr(health, "_database_and_migrations_ready", fail_if_called)

    assert asyncio.run(web.live()) == {"status": "alive"}


def test_readiness_fails_closed_for_missing_secrets_and_policies(monkeypatch) -> None:
    async def database_ready(env):
        return True, True

    monkeypatch.setattr(health, "_database_and_migrations_ready", database_ready)

    result = asyncio.run(health.readiness({"DATABASE_URL": "postgresql://synthetic"}))

    assert result.ready is False
    assert result.checks == {
        "database": True,
        "migrations": True,
        "secrets": False,
        "policy_versions": False,
    }


def test_readiness_does_not_require_model_provider_configuration(monkeypatch) -> None:
    async def database_ready(env):
        return True, True

    monkeypatch.setattr(health, "_database_and_migrations_ready", database_ready)
    env = {
        "DATABASE_URL": "postgresql://synthetic",
        "PLS_TELEGRAM_BOT_TOKEN": "synthetic-token",
        "PLS_TELEGRAM_WEBHOOK_SECRET": "synthetic-secret",
        "PLS_PRIORITY_POLICY_VERSION": "10-decisions-log-v2:PLS-011",
        "PLS_GUARD_POLICY_VERSION": "03-state-machine-v2",
        "PLS_GATE_POLICY_VERSION": "05-gates-v2",
    }

    result = asyncio.run(health.readiness(env))

    assert result == ReadinessResult(
        ready=True,
        checks={
            "database": True,
            "migrations": True,
            "secrets": True,
            "policy_versions": True,
        },
    )


def test_ready_endpoint_returns_503_when_readiness_fails(monkeypatch) -> None:
    async def not_ready():
        return ReadinessResult(
            ready=False,
            checks={
                "database": False,
                "migrations": False,
                "secrets": True,
                "policy_versions": True,
            },
        )

    monkeypatch.setattr(web, "readiness", not_ready)
    response = Response()

    payload = asyncio.run(web.ready(response))

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert payload["status"] == "not_ready"


@pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the live readiness checks",
)
def test_readiness_refuses_more_than_one_applied_migration_head(
    migrated_database: str,
) -> None:
    """Readiness requires exactly the declared head, not a schema with another."""
    extra_head = "0000_second_head"
    connection = psycopg.connect(migrated_database, autocommit=True)
    try:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM alembic_version WHERE version_num = %s", (extra_head,))
            cursor.execute("INSERT INTO alembic_version (version_num) VALUES (%s)", (extra_head,))
        database_ready, migrations_ready = asyncio.run(
            health._database_and_migrations_ready(
                {
                    "DATABASE_URL": migrated_database,
                    "PLS_EXPECTED_MIGRATION_HEAD": EXPECTED_HEAD,
                }
            )
        )
        assert database_ready is True
        assert migrations_ready is False
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM alembic_version WHERE version_num = %s", (extra_head,))
        connection.close()

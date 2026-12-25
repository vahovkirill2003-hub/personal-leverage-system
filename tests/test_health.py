import asyncio
import os

import pytest
from fastapi import Response, status

from pls import health
from pls.health import ReadinessResult
from pls.processes import web

TEST_DATABASE_URL = os.environ.get("PLS_TEST_DATABASE_URL", "")
EXPECTED_HEAD = "0007_monitor_hold_notification"


def _ready_env(**overrides: str) -> dict[str, str]:
    env = {
        "DATABASE_URL": "postgresql://synthetic",
        "PLS_TELEGRAM_BOT_TOKEN": "synthetic-token",
        "PLS_TELEGRAM_WEBHOOK_SECRET": "synthetic-secret",
        "PLS_PRIORITY_POLICY_VERSION": "10-decisions-log-v2:PLS-011",
        "PLS_GUARD_POLICY_VERSION": "03-state-machine-v2",
        "PLS_GATE_POLICY_VERSION": "05-gates-v2",
        "PLS_EXPECTED_MIGRATION_HEAD": EXPECTED_HEAD,
    }
    env.update(overrides)
    return env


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


def test_ready_endpoint_returns_ready_when_every_check_passes(monkeypatch) -> None:
    async def ready():
        return ReadinessResult(
            ready=True,
            checks={
                "database": True,
                "migrations": True,
                "secrets": True,
                "policy_versions": True,
            },
        )

    monkeypatch.setattr(web, "readiness", ready)
    response = Response()

    payload = asyncio.run(web.ready(response))

    assert response.status_code != status.HTTP_503_SERVICE_UNAVAILABLE
    assert payload["status"] == "ready"


def test_whitespace_only_secrets_and_policies_fail_closed(monkeypatch) -> None:
    async def database_ready(env):
        return True, True

    monkeypatch.setattr(health, "_database_and_migrations_ready", database_ready)

    result = asyncio.run(
        health.readiness(
            _ready_env(
                PLS_TELEGRAM_BOT_TOKEN="   ",
                PLS_GUARD_POLICY_VERSION="\t",
            )
        )
    )

    assert result.ready is False
    assert result.checks["secrets"] is False
    assert result.checks["policy_versions"] is False


def test_readiness_fails_closed_when_the_database_url_is_missing() -> None:
    database_ready, migrations_ready = asyncio.run(
        health._database_and_migrations_ready({"DATABASE_URL": "  "})
    )
    assert (database_ready, migrations_ready) == (False, False)


def test_readiness_fails_closed_when_the_database_cannot_be_reached() -> None:
    database_ready, migrations_ready = asyncio.run(
        health._database_and_migrations_ready(
            {"DATABASE_URL": "postgresql://pls_test:pls_test_only@127.0.0.1:1/pls_test"}
        )
    )
    assert (database_ready, migrations_ready) == (False, False)


@pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the live readiness checks",
)
def test_readiness_accepts_the_migrated_head(migrated_database: str) -> None:
    database_ready, migrations_ready = asyncio.run(
        health._database_and_migrations_ready(
            {
                "DATABASE_URL": migrated_database,
                "PLS_EXPECTED_MIGRATION_HEAD": EXPECTED_HEAD,
            }
        )
    )
    assert (database_ready, migrations_ready) == (True, True)


@pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the live readiness checks",
)
def test_readiness_refuses_a_head_the_deployment_did_not_expect(migrated_database: str) -> None:
    database_ready, migrations_ready = asyncio.run(
        health._database_and_migrations_ready(
            {
                "DATABASE_URL": migrated_database,
                "PLS_EXPECTED_MIGRATION_HEAD": "0000_not_this_head",
            }
        )
    )
    assert database_ready is True
    assert migrations_ready is False


@pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the live readiness checks",
)
def test_readiness_refuses_an_undeclared_head_once_migrations_exist(
    migrated_database: str,
) -> None:
    """An applied schema with no declared head is unready, not silently current."""
    database_ready, migrations_ready = asyncio.run(
        health._database_and_migrations_ready({"DATABASE_URL": migrated_database})
    )
    assert database_ready is True
    assert migrations_ready is False


@pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="PLS_TEST_DATABASE_URL is required for the live readiness checks",
)
def test_a_database_without_a_migration_table_is_ready_only_when_no_head_is_declared() -> None:
    """`to_regclass` missing: ready only if the deployment also declares no head."""
    bare = TEST_DATABASE_URL.rsplit("/", 1)[0] + "/postgres"

    undeclared = asyncio.run(health._database_and_migrations_ready({"DATABASE_URL": bare}))
    declared = asyncio.run(
        health._database_and_migrations_ready(
            {"DATABASE_URL": bare, "PLS_EXPECTED_MIGRATION_HEAD": EXPECTED_HEAD}
        )
    )

    assert undeclared == (True, True)
    assert declared == (True, False)

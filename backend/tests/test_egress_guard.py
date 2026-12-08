"""W2.3 / contracts C3, C4: the egress-guard gate and its /health field.

The guard is active only while its container exists, runs and reports
``healthy``; any Docker failure is inactive. Non-local ingress refuses the
build while inactive unless EPHEMERAL_ALLOW_UNGUARDED=true. conftest
patches the probe to "active"; these tests drive it explicitly.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from docker.errors import APIError, NotFound
from fastapi.testclient import TestClient
from pipeline_helpers import wire_pipeline
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings, get_settings
from app.database import init_db
from app.main import create_app
from app.services import docker as docker_module
from app.services.docker import (
    DockerService,
    GuardStatus,
    egress_guard_label,
    egress_guard_status,
)
from app.services.docker import inspect_egress_guard as real_inspect  # pre-patch
from app.services.github import GitHubService

SHA = "1" * 40
INACTIVE = GuardStatus(False, "container 'ephemeral-egress-guard' not found")


def _settings(**kw: Any) -> Settings:
    return Settings(github_app_id="1", github_webhook_secret="s", **kw)


def _client_with(attrs: Any = None, error: Exception | None = None) -> MagicMock:
    client = MagicMock()
    if error is not None:
        client.containers.get.side_effect = error
    else:
        client.containers.get.return_value.attrs = attrs
    return client


class TestInspect:
    @pytest.mark.parametrize(
        ("attrs", "error", "active", "detail"),
        [
            ({"State": {"Status": "running", "Health": {"Status": "healthy"}}},
             None, True, "running and healthy"),
            ({"State": {"Status": "running", "Health": {"Status": "starting"}}},
             None, False, "health is starting"),
            ({"State": {"Status": "running"}}, None, False, "health is not reported"),
            ({"State": {"Status": "exited"}}, None, False, "is exited"),
            ({}, None, False, "is unknown"),
            (None, None, False, "is unknown"),
            (None, NotFound("nope"), False, "not found"),
            (None, APIError("daemon"), False, "Docker API error (APIError)"),
            (None, ConnectionError("refused"), False, "Docker API error"),
        ],
    )
    def test_states(self, attrs: Any, error: Any, active: bool, detail: str) -> None:
        client = _client_with(attrs, error)
        with patch("app.services.docker.docker.DockerClient", return_value=client) as cls:
            status = real_inspect(_settings(guard_container="g"))
        assert status.active is active
        assert detail in status.detail
        cls.assert_called_once()
        assert cls.call_args.kwargs["base_url"] == _settings().docker_host
        client.containers.get.assert_called_once_with("g")
        client.close.assert_called_once()

    def test_client_construction_failure_is_inactive(self) -> None:
        with patch(
            "app.services.docker.docker.DockerClient", side_effect=RuntimeError("x")
        ):
            assert real_inspect(_settings()).active is False


class TestStatusCache:
    async def test_cached_briefly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []

        def probe(settings: Settings) -> GuardStatus:
            calls.append(settings.guard_container)
            return INACTIVE

        monkeypatch.setattr(docker_module, "inspect_egress_guard", probe)
        settings = _settings()
        assert await egress_guard_status(settings) == INACTIVE
        assert await egress_guard_status(settings) == INACTIVE
        assert calls == ["ephemeral-egress-guard"]
        assert docker_module.GUARD_CACHE_SECONDS <= 10
        # Expired entries are re-probed.
        key = (settings.docker_host, settings.guard_container)
        docker_module._guard_cache[key] = (time.monotonic() - 1, INACTIVE)
        await egress_guard_status(settings)
        assert len(calls) == 2
        # Another container name is its own cache entry.
        await egress_guard_status(_settings(guard_container="other"))
        assert calls[-1] == "other"

    async def test_timeout_is_inactive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(docker_module, "GUARD_CHECK_TIMEOUT", 0.01)
        monkeypatch.setattr(
            docker_module, "inspect_egress_guard", lambda s: time.sleep(0.2) or INACTIVE
        )
        status = await egress_guard_status(_settings())
        assert status == GuardStatus(False, "Docker API timeout")

    async def test_default_settings(self) -> None:
        assert (await egress_guard_status()).active is True  # conftest default


def test_labels() -> None:
    active = GuardStatus(True, "ok")
    assert egress_guard_label(active, _settings()) == "active"
    assert egress_guard_label(active, _settings(allow_unguarded=True)) == "active"
    assert egress_guard_label(INACTIVE, _settings()) == "inactive"
    assert egress_guard_label(INACTIVE, _settings(allow_unguarded=True)) == "unguarded"


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    defaults = Settings()
    assert defaults.guard_container == "ephemeral-egress-guard"
    assert defaults.allow_unguarded is False
    assert defaults.traefik_container == "traefik"
    monkeypatch.setenv("EPHEMERAL_GUARD_CONTAINER", "fw")
    monkeypatch.setenv("EPHEMERAL_ALLOW_UNGUARDED", "true")
    monkeypatch.setenv("EPHEMERAL_TRAEFIK_CONTAINER", "edge")
    settings = Settings()
    assert (settings.guard_container, settings.allow_unguarded, settings.traefik_container) == (
        "fw", True, "edge",
    )


# --- /health (C4) ---------------------------------------------------------------


class TestHealthField:
    @pytest.mark.parametrize(
        ("status", "unguarded", "expected"),
        [
            (GuardStatus(True, "ok"), "false", "active"),
            (INACTIVE, "false", "inactive"),
            (INACTIVE, "true", "unguarded"),
        ],
    )
    def test_reports_guard_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: GuardStatus,
        unguarded: str,
        expected: str,
    ) -> None:
        monkeypatch.setenv("EPHEMERAL_ALLOW_UNGUARDED", unguarded)
        get_settings.cache_clear()
        monkeypatch.setattr(docker_module, "inspect_egress_guard", lambda s: status)
        resp = TestClient(create_app()).get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["egress_guard"] == expected


# --- the gate in create_preview (C3) ---------------------------------------------


@pytest.fixture
def sessions(tmp_path: Path) -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'g.db'}", poolclass=NullPool
    )
    asyncio.run(init_db(engine))
    return async_sessionmaker(engine, expire_on_commit=False)


async def _create(sessions, tmp_path: Path, settings: Settings):  # type: ignore[no-untyped-def]
    service = GitHubService(settings)
    service.notifier = AsyncMock()
    async with sessions() as db:
        docker = DockerService(settings=settings, db_session=db)
        wire_pipeline(service, docker, tmp_path)
        result = await service.create_preview(
            "owner", "repo", 7, "main", SHA, docker_service=docker
        )
    return result, docker, service


class TestGate:
    @pytest.fixture(autouse=True)
    def _inactive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(docker_module, "inspect_egress_guard", lambda s: INACTIVE)

    @pytest.mark.parametrize("mode", ["cloudflare-tunnel", "acme"])
    async def test_public_ingress_refuses_without_guard(
        self, sessions, tmp_path: Path, mode: str
    ) -> None:
        result, docker, service = await _create(sessions, tmp_path, _settings(ingress=mode))
        assert result["status"] == "refused"
        assert result["message"].startswith("egress guard inactive: container")
        assert "EPHEMERAL_ALLOW_UNGUARDED=true" in result["message"]
        docker.fetch_pr_head.assert_not_awaited()
        docker.compose_build.assert_not_awaited()
        reason = service.notifier.failed.call_args.args[1]
        assert reason == result["message"]

    async def test_allow_unguarded_builds_with_warning(
        self, sessions, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            result, docker, _ = await _create(
                sessions, tmp_path, _settings(ingress="acme", allow_unguarded=True)
            )
        assert result["status"] == "created"
        docker.compose_build.assert_awaited_once()
        assert "EPHEMERAL_ALLOW_UNGUARDED=true" in caplog.text

    async def test_local_ingress_only_warns(
        self, sessions, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            result, docker, _ = await _create(sessions, tmp_path, _settings(ingress="local"))
        assert result["status"] == "created"
        assert "EPHEMERAL_INGRESS=local" in caplog.text

    async def test_invalid_ingress_fails_closed(self) -> None:
        service = GitHubService(_settings(ingress="bogus"))
        reason = await service._egress_guard_refusal()
        assert reason is not None and reason.startswith("egress guard inactive")


async def test_active_guard_builds_on_public_ingress(sessions, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    result, docker, _ = await _create(sessions, tmp_path, _settings(ingress="acme"))
    assert result["status"] == "created"
    docker.compose_build.assert_awaited_once()

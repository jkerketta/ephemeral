"""/ready and /metrics: behaviour and the internal-only guard."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import metrics as metric_defs
from app.database import init_db
from app.main import create_app
from app.models import Job, PreviewEnvironment
from app.routers import health
from app.routers import metrics as metrics_router

INTERNAL = ("172.18.0.5", 5000)


@pytest.fixture
def session_maker(tmp_path: Path) -> Iterator[async_sessionmaker]:  # type: ignore[type-arg]
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")
    asyncio.run(init_db(engine))
    yield async_sessionmaker(engine, expire_on_commit=False)
    asyncio.run(engine.dispose())


def _client(host: tuple[str, int] = INTERNAL) -> TestClient:
    inner = create_app()

    async def app(scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] == "http":
            scope = {**scope, "client": host}
        await inner(scope, receive, send)

    return TestClient(app)


def _docker_ok() -> MagicMock:
    svc = MagicMock()
    svc._get_client.return_value.ping.return_value = True
    return svc


class TestReady:
    def test_ready_ok(self, session_maker) -> None:  # type: ignore[no-untyped-def]
        with (
            patch.object(health, "async_session", session_maker),
            patch.object(health, "DockerService", return_value=_docker_ok()),
        ):
            resp = _client().get("/ready")
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "ready", "db": "ok", "docker": "ok", "webhook": "configured",
        }

    def test_docker_down_is_503(self, session_maker) -> None:  # type: ignore[no-untyped-def]
        svc = MagicMock()
        svc._get_client.side_effect = RuntimeError("secret detail")
        with (
            patch.object(health, "async_session", session_maker),
            patch.object(health, "DockerService", return_value=svc),
        ):
            resp = _client().get("/ready")
        assert resp.status_code == 503
        body = resp.json()
        assert body["db"] == "ok"
        assert body["docker"] == "error: RuntimeError"
        assert "secret" not in resp.text

    def test_db_down_and_unconfigured_is_503(self) -> None:
        def broken() -> object:
            raise ConnectionError("nope")

        with (
            patch.object(health, "async_session", broken),
            patch.object(health, "DockerService", return_value=_docker_ok()),
            patch.object(health, "is_configured", return_value=False),
        ):
            resp = _client().get("/ready")
        assert resp.status_code == 503
        body = resp.json()
        assert body["db"].startswith("error:")
        assert body["webhook"].startswith("error:")

    def test_timeout_reported(self) -> None:
        class Slow:
            async def __aenter__(self) -> None:
                await asyncio.sleep(1)

            async def __aexit__(self, *exc: object) -> bool:
                return False

        with (
            patch.object(health, "CHECK_TIMEOUT_SECONDS", 0.01),
            patch.object(health, "async_session", Slow),
            patch.object(health, "DockerService", return_value=_docker_ok()),
        ):
            resp = _client().get("/ready")
        assert resp.status_code == 503
        assert resp.json()["db"] == "error: timeout"

    def test_health_unchanged(self) -> None:
        assert _client(("8.8.8.8", 1)).get("/health").status_code == 200


class TestMetrics:
    def test_exposes_prometheus_and_refreshes_gauges(self, session_maker) -> None:  # type: ignore[no-untyped-def]
        async def seed() -> None:
            async with session_maker() as s:
                for i, st in enumerate(("building", "running", "failed")):
                    s.add(PreviewEnvironment(
                        pr_number=i, repository="o/r", branch="b",
                        commit_sha="a" * 40, status=st,
                    ))
                s.add(Job(repository="o/r", pr_number=1, kind="upsert", status="pending", attempts=0))
                s.add(Job(repository="o/r", pr_number=2, kind="upsert", status="done", attempts=0))
                await s.commit()

        asyncio.run(seed())
        with patch.object(metrics_router, "async_session", session_maker):
            resp = _client().get("/metrics")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/plain")
        assert "ephemeral_builds_total" in resp.text or "ephemeral_active_previews" in resp.text
        assert metric_defs.ACTIVE_PREVIEWS._value.get() == 2
        assert metric_defs.JOBS_PENDING._value.get() == 1
        assert "ephemeral_active_previews 2.0" in resp.text

    def test_db_error_does_not_500(self) -> None:
        def broken() -> object:
            raise ConnectionError("down")

        with patch.object(metrics_router, "async_session", broken):
            assert _client().get("/metrics").status_code == 200

    @pytest.mark.parametrize("value", ["0", "false", "off"])
    def test_disabled_via_env(self, monkeypatch, value) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setenv("EPHEMERAL_METRICS", value)
        assert _client().get("/metrics").status_code == 404

    def test_enabled_by_default(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.delenv("EPHEMERAL_METRICS", raising=False)
        assert metrics_router.metrics_enabled() is True


class TestInternalGuard:
    @pytest.mark.parametrize("path", ["/ready", "/metrics"])
    def test_public_client_ip_404(self, path: str) -> None:
        assert _client(("8.8.8.8", 1)).get(path).status_code == 404

    @pytest.mark.parametrize("path", ["/ready", "/metrics"])
    def test_public_forwarded_for_404(self, path: str) -> None:
        resp = _client().get(path, headers={"X-Forwarded-For": "8.8.8.8, 172.18.0.2"})
        assert resp.status_code == 404

    @pytest.mark.parametrize("path", ["/ready", "/metrics"])
    @pytest.mark.parametrize(
        "header",
        [
            {"X-Forwarded-For": "10.0.0.7"},  # preview IP relayed by Traefik
            {"x-forwarded-for": "127.0.0.1"},
            {"X-Real-Ip": "172.20.0.3"},
            {"Forwarded": "for=172.20.0.3"},
            {"X-Forwarded-Host": "ephemeral.local"},
            {"X-Forwarded-Proto": "http"},
        ],
    )
    def test_any_proxied_request_is_refused(self, path: str, header: dict) -> None:
        """A preview reaches the backend only through Traefik, which always
        adds forwarding headers carrying a private preview address."""
        assert _client().get(path, headers=header).status_code == 404

    def test_direct_private_client_allowed(self) -> None:
        with patch.object(metrics_router, "async_session", side_effect=ConnectionError):
            resp = _client(("127.0.0.1", 9)).get("/metrics")
        assert resp.status_code == 200

    def test_garbage_forwarded_for_404(self) -> None:
        resp = _client().get("/metrics", headers={"X-Forwarded-For": "not-an-ip"})
        assert resp.status_code == 404

    def test_unparseable_client_404(self) -> None:
        assert _client(("testclient", 1)).get("/metrics").status_code == 404

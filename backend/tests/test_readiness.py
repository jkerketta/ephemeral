"""Tests for startup validation of required GitHub configuration.

Misconfiguration must NOT crash-loop the service: the app boots with a
healthy /health while /webhook refuses work (503) until the config is
fixed, and the problem is logged at CRITICAL at startup.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app import readiness
from app.config import Settings


@pytest.fixture
def client() -> TestClient:
    """A test client bound to a fresh app with the webhook router."""
    from fastapi import FastAPI

    from app.routers.webhook import router as webhook_router

    app = FastAPI()
    app.include_router(webhook_router)
    return TestClient(app)


class TestFindConfigProblems:
    def test_complete_configuration_has_no_problems(
        self, rsa_key_pair: tuple[str, str], tmp_path: object
    ) -> None:
        key_path = tmp_path / "k.pem"  # type: ignore[attr-defined]
        key_path.write_text(rsa_key_pair[0])
        settings = Settings(
            github_app_id="12345",
            github_webhook_secret="secret",
            github_app_private_key_path=str(key_path),
        )
        assert readiness.find_config_problems(settings) == []

    def test_missing_app_id_is_reported(self) -> None:
        problems = readiness.find_config_problems(
            Settings(github_app_id="", github_webhook_secret="s")
        )
        assert any("GITHUB_APP_ID" in p for p in problems)

    def test_missing_webhook_secret_is_reported(self) -> None:
        problems = readiness.find_config_problems(
            Settings(github_app_id="1", github_webhook_secret="")
        )
        assert any("GITHUB_WEBHOOK_SECRET" in p for p in problems)

    def test_missing_private_key_file_is_reported(self, tmp_path: object) -> None:
        problems = readiness.find_config_problems(
            Settings(
                github_app_id="1",
                github_webhook_secret="s",
                github_app_private_key_path=str(tmp_path / "nope.pem"),  # type: ignore[attr-defined]
            )
        )
        assert any("private key" in p for p in problems)

    def test_corrupt_private_key_is_reported(
        self, tmp_path: object
    ) -> None:
        # Mirrors the compose /dev/null fallback mount: readable but empty.
        key_path = tmp_path / "empty.pem"  # type: ignore[attr-defined]
        key_path.write_text("")
        problems = readiness.find_config_problems(
            Settings(
                github_app_id="1",
                github_webhook_secret="s",
                github_app_private_key_path=str(key_path),
            )
        )
        assert any("not a valid PEM" in p for p in problems)


class TestIsConfiguredGate:
    @pytest.mark.asyncio
    async def test_unconfigured_logs_critical_and_returns_false(
        self,
        rsa_key_pair: tuple[str, str],
        tmp_path: object,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        readiness.reset_validation()
        with caplog.at_level("CRITICAL", logger="app.readiness"):
            assert readiness.is_configured(
                Settings(
                    github_app_id="",
                    github_webhook_secret="",
                    github_app_private_key_path="/nonexistent/x.pem",
                )
            ) is False
        assert any(
            record.levelname == "CRITICAL" for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_repeated_failures_do_not_reflood_critical_logs(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """While unconfigured every webhook would otherwise emit N
        CRITICAL lines — a log-flood vector. Log the full set once; stay
        quiet until the problem set actually changes."""
        bad_settings = Settings(github_app_id="")
        readiness.reset_validation()

        with caplog.at_level("CRITICAL", logger="app.readiness"):
            assert readiness.is_configured(bad_settings) is False
            first_count = sum(
                1 for r in caplog.records if r.levelname == "CRITICAL"
            )
            for _ in range(5):
                assert readiness.is_configured(bad_settings) is False

        second_count = sum(
            1 for r in caplog.records if r.levelname == "CRITICAL"
        )
        assert first_count >= 1
        assert second_count == first_count

    @pytest.mark.asyncio
    async def test_changed_problem_set_is_logged_again(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        readiness.reset_validation()
        with caplog.at_level("CRITICAL", logger="app.readiness"):
            readiness.is_configured(Settings(github_app_id=""))
            before = sum(
                1 for r in caplog.records if r.levelname == "CRITICAL"
            )
            # A different (larger) problem set must be reported.
            readiness.is_configured(
                Settings(github_app_id="", github_webhook_secret="")
            )
            after = sum(
                1 for r in caplog.records if r.levelname == "CRITICAL"
            )
        assert after > before

    def test_valid_result_is_cached_until_reset(
        self, rsa_key_pair: tuple[str, str], tmp_path: object
    ) -> None:
        readiness.reset_validation()
        key_path = tmp_path / "ok.pem"  # type: ignore[attr-defined]
        key_path.write_text(rsa_key_pair[0])
        settings = Settings(
            github_app_id="12345",
            github_webhook_secret="secret",
            github_app_private_key_path=str(key_path),
        )
        assert readiness.is_configured(settings) is True
        # Break the config afterwards: the successful state persists for
        # the life of the process (env changes require a restart anyway).
        key_path.unlink()
        assert readiness.is_configured(settings) is True
        readiness.reset_validation()
        assert readiness.is_configured(settings) is False


class TestWebhookRefusesWhenUnconfigured:
    @pytest.fixture
    def unconfigured(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("GITHUB_APP_ID", "")
        monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "")
        from app.config import get_settings

        get_settings.cache_clear()
        readiness.reset_validation()
        yield
        get_settings.cache_clear()
        readiness.reset_validation()

    def test_webhook_returns_503_when_not_configured(
        self, client: TestClient, unconfigured: None
    ) -> None:
        response = client.post("/webhook", content=b"{}")
        assert response.status_code == 503
        assert "not configured" in response.json()["detail"].lower()

    def test_health_stays_healthy_when_not_configured(
        self, unconfigured: None
    ) -> None:
        from app.main import app as main_app

        with patch("app.main.init_db", new_callable=AsyncMock):
            with TestClient(main_app) as test_client:
                response = test_client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert response.json()["webhook"] == "unconfigured"

    def test_health_reports_webhook_configured_when_secret_set(self) -> None:
        from app.main import app as main_app

        with patch("app.main.init_db", new_callable=AsyncMock):
            with TestClient(main_app) as test_client:
                response = test_client.get("/health")
        assert response.status_code == 200
        assert response.json()["webhook"] == "configured"

"""Tests for webhook router and event parsing."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.routers.webhook import handle_pull_request, parse_webhook_event, router
from app.schemas import WebhookEvent


@pytest.fixture
def client() -> TestClient:
    """Create a test client with the webhook router."""
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture
def async_client_factory():
    """Return an async client factory bound to a fresh app with the router."""
    def _factory() -> AsyncClient:
        app = FastAPI()
        app.include_router(router)
        return AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        )
    return _factory


async def _drain_background_tasks() -> None:
    """Wait for spawned background processing tasks to finish."""
    from app.routers.webhook import _background_tasks

    pending = [t for t in list(_background_tasks) if not t.done()]
    if pending:
        await asyncio.gather(*pending)
    _background_tasks.clear()


@pytest.fixture
def webhook_secret() -> bytes:
    """Return the test webhook secret."""
    return b"test-secret-for-hmac"


def _sign_payload(payload: bytes, secret: bytes) -> str:
    """Generate an HMAC-SHA256 signature for a payload."""
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


class TestParseWebhookEvent:
    """Tests for parse_webhook_event."""

    def test_parse_pr_opened_event(self) -> None:
        """Should correctly parse a pull_request opened event."""
        payload = {
            "action": "opened",
            "pull_request": {
                "number": 42,
                "head": {"ref": "feature/test", "sha": "abc123"},
            },
            "repository": {"full_name": "owner/repo"},
            "installation": {"id": 99},
        }
        event = parse_webhook_event("pull_request", payload)

        assert event.event_type == "pull_request"
        assert event.action == "opened"
        assert event.repository_full_name == "owner/repo"
        assert event.pr_number == 42
        assert event.branch == "feature/test"
        assert event.commit_sha == "abc123"
        assert event.installation_id == 99

    def test_parse_installation_created_event(self) -> None:
        """Should correctly parse an installation created event."""
        payload = {
            "action": "created",
            "installation": {"id": 55},
            "repository": {"full_name": "owner/repo"},
        }
        event = parse_webhook_event("installation", payload)

        assert event.event_type == "installation"
        assert event.action == "created"
        assert event.installation_id == 55

    def test_parse_unknown_event(self) -> None:
        """Should handle unknown event types gracefully."""
        payload = {"action": "completed"}
        event = parse_webhook_event("workflow_run", payload)

        assert event.event_type == "workflow_run"
        assert event.action == "completed"
        assert event.repository_full_name is None


class TestWebhookEndpoint:
    """Tests for the /webhook endpoint."""

    @pytest.mark.asyncio
    async def test_valid_webhook_returns_202(
        self, async_client_factory, webhook_secret: bytes
    ) -> None:
        """A valid signed PR webhook should return 202 immediately."""
        payload = b'{"action": "opened", "pull_request": {"number": 1, "head": {"ref": "main", "sha": "abc"}}, "repository": {"full_name": "o/r"}}'
        sig = _sign_payload(payload, webhook_secret)

        mock_result = {"status": "created", "message": "Preview created"}
        with patch(
            "app.routers.webhook.handle_pull_request",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_handler:
            async with async_client_factory() as client:
                response = await client.post(
                    "/webhook",
                    content=payload,
                    headers={
                        "X-GitHub-Event": "pull_request",
                        "X-Hub-Signature-256": f"sha256={sig}",
                        "Content-Type": "application/json",
                    },
                )
                await _drain_background_tasks()
            mock_handler.assert_called_once()

        assert response.status_code == 202
        data = response.json()
        assert data["status"] == "accepted"
        assert data["event_type"] == "pull_request"

    def test_invalid_signature_returns_401(
        self, client: TestClient
    ) -> None:
        """An invalid signature should return 401."""
        payload = b'{"action": "opened"}'

        response = client.post(
            "/webhook",
            content=payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-Hub-Signature-256": "sha256=invalid",
                "Content-Type": "application/json",
            },
        )

        assert response.status_code == 401

    def test_missing_signature_returns_401(
        self, client: TestClient
    ) -> None:
        """Missing signature header should return 401."""
        payload = b'{"action": "opened"}'

        response = client.post(
            "/webhook",
            content=payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "Content-Type": "application/json",
            },
        )

        assert response.status_code == 401

    def test_non_ascii_signature_returns_401_not_500(
        self, client: TestClient
    ) -> None:
        """Non-ASCII signature headers must be a clean 401, never a
        TypeError leaking out as a 500."""
        payload = b'{"action": "opened"}'

        response = client.post(
            "/webhook",
            content=payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-Hub-Signature-256": (
                    "sha256=" + "\xe9\xab" * 32
                ).encode("latin-1"),
                "Content-Type": "application/json",
            },
        )

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_pr_synchronize_event(
        self, async_client_factory, webhook_secret: bytes
    ) -> None:
        """Should accept and background-process synchronize events."""
        payload = b'{"action": "synchronize", "pull_request": {"number": 5, "head": {"ref": "feat", "sha": "def"}}, "repository": {"full_name": "o/r"}}'
        sig = _sign_payload(payload, webhook_secret)

        mock_result = {"status": "created", "message": "Preview recreated"}
        with patch(
            "app.routers.webhook.handle_pull_request",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_handler:
            async with async_client_factory() as client:
                response = await client.post(
                    "/webhook",
                    content=payload,
                    headers={
                        "X-GitHub-Event": "pull_request",
                        "X-Hub-Signature-256": f"sha256={sig}",
                        "Content-Type": "application/json",
                    },
                )
                await _drain_background_tasks()
            mock_handler.assert_called_once()

        assert response.status_code == 202

    @pytest.mark.asyncio
    async def test_pr_closed_event(
        self, async_client_factory, webhook_secret: bytes
    ) -> None:
        """Should accept and background-process closed events."""
        payload = b'{"action": "closed", "pull_request": {"number": 3, "head": {"ref": "fix", "sha": "ghi"}}, "repository": {"full_name": "o/r"}}'
        sig = _sign_payload(payload, webhook_secret)

        mock_result = {"status": "torn_down", "message": "Preview removed"}
        with patch(
            "app.routers.webhook.handle_pull_request",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_handler:
            async with async_client_factory() as client:
                response = await client.post(
                    "/webhook",
                    content=payload,
                    headers={
                        "X-GitHub-Event": "pull_request",
                        "X-Hub-Signature-256": f"sha256={sig}",
                        "Content-Type": "application/json",
                    },
                )
                await _drain_background_tasks()
            mock_handler.assert_called_once()

        assert response.status_code == 202

    def test_installation_created_event(
        self, client: TestClient, webhook_secret: bytes
    ) -> None:
        """Should handle installation created events."""
        payload = b'{"action": "created", "installation": {"id": 42}}'
        sig = _sign_payload(payload, webhook_secret)

        response = client.post(
            "/webhook",
            content=payload,
            headers={
                "X-GitHub-Event": "installation",
                "X-Hub-Signature-256": f"sha256={sig}",
                "Content-Type": "application/json",
            },
        )

        assert response.status_code == 200
        assert response.json()["message"] == "Installation registered"

    def test_unknown_event_type(
        self, client: TestClient, webhook_secret: bytes
    ) -> None:
        """Should handle unknown event types gracefully."""
        payload = b'{"action": "completed"}'
        sig = _sign_payload(payload, webhook_secret)

        response = client.post(
            "/webhook",
            content=payload,
            headers={
                "X-GitHub-Event": "workflow_run",
                "X-Hub-Signature-256": f"sha256={sig}",
                "Content-Type": "application/json",
            },
        )

        assert response.status_code == 200
        assert response.json()["status"] == "ignored"


class TestHandlePullRequest:
    """Tests for the handle_pull_request handler function."""

    @pytest.mark.asyncio
    async def test_opened_action_creates_preview(self) -> None:
        """Should create preview on PR opened."""
        event = WebhookEvent(
            event_type="pull_request",
            action="opened",
            repository_full_name="owner/repo",
            pr_number=42,
            branch="feature/test",
            commit_sha="abc123",
        )

        mock_docker_service = MagicMock()
        mock_docker_service._db = MagicMock()
        mock_docker_service.get_preview_by_pr = AsyncMock(return_value=None)

        mock_github_service = MagicMock()
        mock_github_service.create_preview = AsyncMock(
            return_value={"status": "created", "preview_url": "https://pr-42.test"}
        )

        with (
            patch("app.routers.webhook.get_github_service", return_value=mock_github_service),
            patch("app.routers.webhook.async_session") as mock_session_ctx,
            patch("app.routers.webhook.DockerService", return_value=mock_docker_service),
        ):
            mock_session = AsyncMock()
            mock_session_ctx.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_ctx.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await handle_pull_request(event)

            assert result["status"] == "created"
            mock_github_service.create_preview.assert_called_once()

    @pytest.mark.asyncio
    async def test_closed_action_tears_down_preview(self) -> None:
        """Should teardown preview on PR closed."""
        event = WebhookEvent(
            event_type="pull_request",
            action="closed",
            repository_full_name="owner/repo",
            pr_number=42,
            branch="feature/test",
            commit_sha="abc123",
        )

        mock_docker_service = MagicMock()
        mock_docker_service._db = MagicMock()

        mock_github_service = MagicMock()
        mock_github_service.teardown_preview = AsyncMock(
            return_value={"status": "torn_down", "message": "Removed"}
        )

        with (
            patch("app.routers.webhook.get_github_service", return_value=mock_github_service),
            patch("app.routers.webhook.async_session") as mock_session_ctx,
            patch("app.routers.webhook.DockerService", return_value=mock_docker_service),
        ):
            mock_session = AsyncMock()
            mock_session_ctx.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_ctx.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await handle_pull_request(event)

            assert result["status"] == "torn_down"
            mock_github_service.teardown_preview.assert_called_once()

    @pytest.mark.asyncio
    async def test_missing_data_returns_ignored(self) -> None:
        """Should return ignored when required data is missing."""
        event = WebhookEvent(
            event_type="pull_request",
            action="opened",
            repository_full_name=None,
            pr_number=None,
        )

        result = await handle_pull_request(event)

        assert result["status"] == "ignored"
        assert "Missing required PR data" in result["message"]

    @pytest.mark.asyncio
    async def test_unhandled_action_returns_ignored(self) -> None:
        """Should return ignored for unhandled PR actions."""
        event = WebhookEvent(
            event_type="pull_request",
            action="labeled",
            repository_full_name="owner/repo",
            pr_number=42,
            branch="main",
            commit_sha="abc",
        )

        result = await handle_pull_request(event)

        assert result["status"] == "ignored"
        assert "Unhandled PR action" in result["message"]

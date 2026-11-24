"""Tests for background (out-of-request) processing of PR webhook events.

GitHub considers a delivery failed unless the server responds within 10
seconds, so the heavy clone/build pipeline must run in a background task
after the request returns 202.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.routers import webhook

SECRET = b"test-secret-for-hmac"


def _sign(payload: bytes) -> str:
    return hmac.new(SECRET, payload, hashlib.sha256).hexdigest()


def _headers(payload: bytes) -> dict[str, str]:
    return {
        "X-GitHub-Event": "pull_request",
        "X-Hub-Signature-256": f"sha256={_sign(payload)}",
        "Content-Type": "application/json",
    }


def _pr_payload(pr: int = 42) -> bytes:
    return json.dumps(
        {
            "action": "opened",
            "pull_request": {
                "number": pr,
                "head": {
                    "ref": "main",
                    "sha": "abc",
                    "repo": {"full_name": "o/r"},
                },
            },
            "repository": {"full_name": "o/r"},
            "installation": {"id": 7},
        }
    ).encode()


@pytest.fixture
def app() -> FastAPI:
    fresh = FastAPI()
    fresh.include_router(webhook.router)
    return fresh


@pytest.fixture(autouse=True)
def _clean_background_tasks() -> None:
    yield
    for task in list(webhook._background_tasks):
        if not task.done():
            task.cancel()
    webhook._background_tasks.clear()


@pytest.fixture
def mock_stack() -> Iterator[MagicMock]:
    """Mock the DB/Docker seams used by the real handle_pull_request."""
    docker_service = MagicMock()
    docker_service._db = MagicMock()
    docker_service.get_preview_by_pr = AsyncMock(return_value=None)

    github_service = MagicMock()
    github_service.create_preview = AsyncMock(
        return_value={"status": "created", "preview_url": "https://x.test"}
    )
    github_service.teardown_preview = AsyncMock(
        return_value={"status": "torn_down", "message": "removed"}
    )

    session_ctx = MagicMock()
    session = AsyncMock()
    session_ctx.return_value.__aenter__ = AsyncMock(return_value=session)
    session_ctx.return_value.__aexit__ = AsyncMock(return_value=False)

    with (
        patch(
            "app.routers.webhook.get_github_service",
            return_value=github_service,
        ),
        patch("app.routers.webhook.async_session", session_ctx),
        patch(
            "app.routers.webhook.DockerService", return_value=docker_service
        ),
    ):
        yield github_service


def _pending_tasks() -> list[asyncio.Task]:
    return [t for t in list(webhook._background_tasks) if not t.done()]


class TestImmediateAck:
    """The request must return 202 without waiting for the build."""

    @pytest.mark.asyncio
    async def test_response_returns_before_build_completes(
        self, app: FastAPI
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_handler(event: object) -> dict[str, str]:
            started.set()
            await release.wait()
            return {"status": "created", "message": "Preview created"}

        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            with patch(
                "app.routers.webhook.handle_pull_request",
                side_effect=slow_handler,
            ):
                payload = _pr_payload()
                # Pre-fix behavior: awaiting the handler inline blocks the
                # request until release, tripping this timeout.
                response = await asyncio.wait_for(
                    client.post(
                        "/webhook", content=payload, headers=_headers(payload)
                    ),
                    timeout=5,
                )

            assert response.status_code == 202
            assert response.json()["status"] == "accepted"

            # Processing runs out-of-request: it started without being
            # waited on and is still running while we hold the response.
            await asyncio.wait_for(started.wait(), timeout=5)
            assert not release.is_set()
            pending = _pending_tasks()
            assert len(pending) == 1

            release.set()
            await asyncio.wait_for(asyncio.gather(*pending), timeout=5)


class TestBackgroundSerialization:
    """Same-PR deliveries must still serialize inside the background path."""

    @pytest.mark.asyncio
    async def test_same_pr_deliveries_never_overlap(self, app: FastAPI) -> None:
        """Two accepted same-PR builds go through the real per-(repo, pr)
        lock: the second must not enter the pipeline until the first is
        done (guards against synchronize-rebuild storms)."""
        from app.config import Settings
        from app.services.github import GitHubService

        order: list[str] = []

        def make_docker() -> MagicMock:
            from pathlib import Path
            from types import SimpleNamespace

            from pipeline_helpers import web_model

            docker = MagicMock()
            docker._db = MagicMock()
            docker._db.commit = AsyncMock()
            docker.get_preview_by_pr = AsyncMock(return_value=None)
            docker.count_active_previews = AsyncMock(return_value=0)
            docker.create_preview_record = AsyncMock(
                side_effect=lambda **kw: SimpleNamespace(
                    id="row", served_sha=None, url=None, container_id=None,
                    **kw,
                )
            )
            docker.fetch_pr_head = AsyncMock(return_value=Path("/tmp/repo"))
            docker.prepare_compose = AsyncMock(
                return_value=(Path("/tmp/repo/compose.yaml"), web_model())
            )

            async def slow_build(*args: object, **kwargs: object) -> None:
                order.append("start")
                await asyncio.sleep(0.05)
                order.append("end")

            docker.compose_build = AsyncMock(side_effect=slow_build)
            docker._ensure_network = AsyncMock()
            docker.compose_up_wait = AsyncMock()
            docker.wait_ready = AsyncMock()
            return docker

        settings = Settings(
            github_app_id="1",
            github_webhook_secret="test-secret-for-hmac",
        )
        service = GitHubService(settings)
        service._get_token_for_repo = AsyncMock(return_value=("tok", 1))  # type: ignore[method-assign]
        dockers: list[MagicMock] = []
        original_docker = webhook.DockerService

        def docker_factory(**kwargs: object) -> MagicMock:
            made = make_docker()
            dockers.append(made)
            return made

        transport = ASGITransport(app=app)
        patches = [
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(
                service, "create_commit_status", new_callable=AsyncMock
            ),
            patch(
                "app.routers.webhook.get_github_service",
                return_value=service,
            ),
            patch(
                "app.routers.webhook.DockerService",
                side_effect=docker_factory,
            ),
        ]
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            with patches[0], patches[1], patches[2], patches[3]:
                payload = _pr_payload()
                first = await client.post(
                    "/webhook", content=payload, headers=_headers(payload)
                )
                assert first.status_code == 202

                # Let delivery #1 acquire the lock and enter the pipeline.
                await asyncio.sleep(0.01)

                payload2 = _pr_payload()
                second = await client.post(
                    "/webhook", content=payload2, headers=_headers(payload2)
                )
                assert second.status_code == 202

                pending = _pending_tasks()
                assert len(pending) == 2
                await asyncio.wait_for(asyncio.gather(*pending), timeout=5)

        assert len(dockers) == 2
        assert original_docker is not None
        # Strict mutual exclusion: delivery #1 completed its build before
        # delivery #2 entered (order start,end,start,end), never overlapped.
        assert order == ["start", "end", "start", "end"]


class TestBackgroundFailure:
    """A failing background task must surface in logs, not lose the ack."""

    @pytest.mark.asyncio
    async def test_failure_is_logged_not_raised_to_client(
        self, app: FastAPI, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def boom(event: object) -> dict[str, str]:
            raise RuntimeError("clone exploded")

        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            with patch(
                "app.routers.webhook.handle_pull_request",
                side_effect=boom,
            ):
                payload = _pr_payload()
                response = await client.post(
                    "/webhook", content=payload, headers=_headers(payload)
                )
                assert response.status_code == 202

                pending = _pending_tasks()
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=5,
                )

        errors = [
            record
            for record in caplog.records
            if record.name == "app.routers.webhook"
            and record.levelno >= logging.ERROR
        ]
        assert errors, "expected an ERROR log for the failed background task"

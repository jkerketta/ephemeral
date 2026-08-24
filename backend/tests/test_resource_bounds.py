"""Tests for resource-exhaustion bounds.

A dedicated 2-worker ThreadPoolExecutor hosts docker/git work so webhook
floods cannot starve the event loop's default executor, and startup
sweeps stale ``ephemeral``-prefixed preview images older than 7 days.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.services.docker import (
    DockerService,
    DockerServiceError,
    get_docker_executor,
)


class TestDedicatedExecutor:
    def test_executor_is_bounded_to_two_workers(self) -> None:
        assert get_docker_executor()._max_workers == 2

    @pytest.mark.asyncio
    async def test_blocking_work_routes_through_dedicated_executor(
        self,
    ) -> None:
        submitted: list[object] = []

        class RecordingExecutor:
            def submit(self, fn, *args, **kwargs):
                from concurrent.futures import Future

                submitted.append(fn)
                future: Future = Future()
                future.set_result(None)
                return future

        service = DockerService()
        with patch(
            "app.services.docker.get_docker_executor",
            return_value=RecordingExecutor(),
        ):
            await service.clone_repo(
                "https://github.com/o/r.git", "main", "abc", "/tmp/x"
            )

        assert len(submitted) == 1


class TestStartupHousekeeping:
    @pytest.mark.asyncio
    async def test_lifespan_sweeps_stale_images(self) -> None:
        from fastapi.testclient import TestClient

        from app import main as app_main

        sweep_mock = AsyncMock(return_value=["ephemeral-preview:old"])

        with (
            patch.object(app_main, "init_db", new_callable=AsyncMock),
            patch.object(
                DockerService, "sweep_stale_images", sweep_mock
            ),
            TestClient(app_main.app) as client,
        ):
            assert client.get("/health").status_code == 200

        sweep_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_lifespan_survives_sweep_failure(self) -> None:
        """Boot must not be blocked by housekeeping problems."""
        from fastapi.testclient import TestClient

        from app import main as app_main

        with (
            patch.object(app_main, "init_db", new_callable=AsyncMock),
            patch.object(
                DockerService,
                "sweep_stale_images",
                AsyncMock(side_effect=RuntimeError("boom")),
            ),
            TestClient(app_main.app) as client,
        ):
            assert client.get("/health").status_code == 200


class TestShutdownDrainsBackgroundWork:
    @pytest.mark.asyncio
    async def test_shutdown_waits_for_in_flight_builds(self) -> None:
        """Engine disposal must not happen under live background builds."""
        import asyncio as aio

        from app.routers import webhook
        from app.services.github import GitHubService

        handler_finished = aio.Event()

        async def slow_handler(event: object) -> dict[str, str]:
            await aio.sleep(0.05)
            handler_finished.set()
            return {"status": "created", "message": "ok"}

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app import main as app_main

        app = FastAPI()
        app.include_router(webhook.router)

        settings = Settings(
            github_app_id="1",
            github_webhook_secret="test-secret-for-hmac",
        )
        service = GitHubService(settings)
        payload = (
            b'{"action": "opened", "pull_request": {"number": 1, '
            b'"head": {"ref": "main", "sha": "abc"}}, '
            b'"repository": {"full_name": "o/r"}}'
        )
        sig = hmac.new(
            b"test-secret-for-hmac", payload, hashlib.sha256
        ).hexdigest()

        with (
            patch.object(app_main, "init_db", new_callable=AsyncMock),
            patch.object(
                app_main.DockerService,
                "sweep_stale_images",
                AsyncMock(return_value=[]),
            ),
            patch(
                "app.routers.webhook.get_github_service",
                return_value=service,
            ),
            patch(
                "app.routers.webhook.handle_pull_request",
                side_effect=slow_handler,
            ),
            TestClient(app_main.app) as client,
        ):
            response = client.post(
                "/webhook",
                content=payload,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-Hub-Signature-256": f"sha256={sig}",
                    "Content-Type": "application/json",
                },
            )
            assert response.status_code == 202
            assert not handler_finished.is_set()

        # Exiting the lifespan (SIGTERM analog) must have drained the
        # tracked background task instead of destroying it mid-flight.
        assert handler_finished.is_set()
        assert all(t.done() for t in webhook._background_tasks)


class TestStaleImageSweep:
    def _image(self, tags: list[str], created: float) -> MagicMock:
        image = MagicMock()
        image.tags = tags
        image.id = "sha256:" + str(hash(tags[0]) % 10**12)
        image.attrs = {"Created": int(created)}
        return image

    @pytest.mark.asyncio
    async def test_removes_only_old_ephemeral_images(self) -> None:
        now = time.time()
        service = DockerService()

        old_image = self._image(
            ["ephemeral-preview:abc123"], now - 8 * 24 * 3600
        )
        fresh_image = self._image(
            ["ephemeral-preview:def456"], now - 3600
        )
        unrelated_image = self._image(["nginx:latest"], now - 90 * 24 * 3600)

        client = MagicMock()
        client.images.list.return_value = [
            old_image,
            fresh_image,
            unrelated_image,
        ]
        with patch.object(service, "_get_client", return_value=client):
            removed = await service.sweep_stale_images(max_age_days=7)

        assert removed == ["ephemeral-preview:abc123"]
        client.images.remove.assert_called_once()
        args = client.images.remove.call_args[0]
        assert args[0] == "ephemeral-preview:abc123"

    @pytest.mark.asyncio
    async def test_daemon_failure_is_swallowed_best_effort(self) -> None:
        service = DockerService()
        client = MagicMock()
        client.images.list.side_effect = DockerServiceError("no daemon")
        # Also tolerate raw DockerException-style failures:
        with patch.object(service, "_get_client", return_value=client):
            removed = await service.sweep_stale_images(max_age_days=7)
        assert removed == []

    @pytest.mark.asyncio
    async def test_individual_image_removal_failure_does_not_stop_sweep(
        self,
    ) -> None:
        now = time.time()
        service = DockerService()
        boom_image = self._image(
            ["ephemeral-pr-1-o-web"], now - 30 * 24 * 3600
        )
        ok_image = self._image(["ephemeral-preview:old"], now - 30 * 24 * 3600)

        client = MagicMock()
        client.images.list.return_value = [boom_image, ok_image]
        client.images.remove.side_effect = [
            RuntimeError("in use"),
            None,
        ]
        with patch.object(service, "_get_client", return_value=client):
            removed = await service.sweep_stale_images(max_age_days=7)

        assert removed == ["ephemeral-preview:old"]
        assert client.images.remove.call_count == 2

    @pytest.mark.asyncio
    async def test_lookalike_registry_images_are_not_swept(self) -> None:
        """Only our known preview image patterns may be force-deleted —
        an operator image merely named 'ephemeral-*' must survive."""
        now = time.time()
        service = DockerService()
        lookalike = self._image(
            ["myregistry/ephemeral-cache:v1"], now - 90 * 24 * 3600
        )
        compose_built = self._image(
            ["ephemeral-pr-42-ownerrepo-web"], now - 30 * 24 * 3600
        )

        client = MagicMock()
        client.images.list.return_value = [lookalike, compose_built]
        with patch.object(service, "_get_client", return_value=client):
            removed = await service.sweep_stale_images(max_age_days=7)

        assert removed == ["ephemeral-pr-42-ownerrepo-web"]
        client.images.remove.assert_called_once()

    @pytest.mark.asyncio
    async def test_raw_docker_errors_are_swallowed(self) -> None:
        """images.list() raising a raw docker error must not propagate."""
        import docker as docker_lib

        service = DockerService()
        client = MagicMock()
        client.images.list.side_effect = docker_lib.errors.APIError("boom")
        with patch.object(service, "_get_client", return_value=client):
            assert await service.sweep_stale_images() == []

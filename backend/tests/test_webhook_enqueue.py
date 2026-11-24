"""Webhook → durable job queue (plan C1): the webhook enqueues and never
builds; delivery rows and jobs commit atomically; 202 contract kept."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from queue_helpers import (  # noqa: F401 - fixture
    all_jobs,
    delivery_ids,
    queue_db,
    signed_headers,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Delivery
from app.routers import webhook
from app.services import jobs

Factory = async_sessionmaker[AsyncSession]


def _pr_body(action: str = "opened", pr: int = 42, sha: str = "abc") -> bytes:
    return json.dumps(
        {
            "action": action,
            "pull_request": {
                "number": pr,
                "head": {"ref": "feat", "sha": sha, "repo": {"full_name": "o/r"}},
            },
            "repository": {"full_name": "o/r"},
            "installation": {"id": 7},
        }
    ).encode()


@pytest.fixture
def client() -> AsyncClient:
    app = FastAPI()
    app.include_router(webhook.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


@pytest.fixture
def github() -> Any:
    """The pipeline must never be reached from the request path."""
    service = MagicMock()
    service.validate_webhook_signature = MagicMock()
    service.create_preview = AsyncMock(side_effect=AssertionError("built inline"))
    service.teardown_preview = AsyncMock(side_effect=AssertionError("torn inline"))
    with patch("app.routers.webhook.get_github_service", return_value=service):
        yield service


class TestPullRequestEnqueue:
    async def test_opened_enqueues_upsert_and_returns_202(
        self, queue_db: Factory, client: AsyncClient, github: Any
    ) -> None:
        body = _pr_body()
        with patch("app.services.worker.notify") as notify:
            async with client:
                response = await client.post(
                    "/webhook",
                    content=body,
                    headers=signed_headers("pull_request", body, "d-1"),
                )
        assert response.status_code == 202
        assert response.json() == {
            "status": "accepted",
            "event_type": "pull_request",
            "message": "Event accepted for background processing",
        }
        [job] = await all_jobs(queue_db)
        assert (job.kind, job.repository, job.pr_number) == ("upsert", "o/r", 42)
        assert (job.branch, job.sha, job.delivery_id) == ("feat", "abc", "d-1")
        assert job.status == "pending"
        assert await delivery_ids(queue_db) == ["d-1"]
        github.create_preview.assert_not_awaited()
        notify.assert_called()

    async def test_closed_enqueues_destroy(
        self, queue_db: Factory, client: AsyncClient, github: Any
    ) -> None:
        body = _pr_body("closed")
        async with client:
            response = await client.post(
                "/webhook", content=body, headers=signed_headers("pull_request", body)
            )
        assert response.status_code == 202
        [job] = await all_jobs(queue_db)
        assert (job.kind, job.sha, job.branch) == ("destroy", None, None)
        github.teardown_preview.assert_not_awaited()

    async def test_rapid_pushes_coalesce(
        self, queue_db: Factory, client: AsyncClient, github: Any
    ) -> None:
        async with client:
            for n, sha in enumerate(("a", "b", "c")):
                body = _pr_body("synchronize", sha=sha)
                response = await client.post(
                    "/webhook",
                    content=body,
                    headers=signed_headers("pull_request", body, f"d-{n}"),
                )
                assert response.status_code == 202
        jobs_ = await all_jobs(queue_db)
        assert [(j.sha, j.status) for j in jobs_] == [
            ("a", "superseded"),
            ("b", "superseded"),
            ("c", "pending"),
        ]

    async def test_ignored_event_enqueues_nothing_but_is_still_202(
        self, queue_db: Factory, client: AsyncClient, github: Any
    ) -> None:
        body = _pr_body("edited")
        async with client:
            response = await client.post(
                "/webhook",
                content=body,
                headers=signed_headers("pull_request", body, "d-x"),
            )
        assert response.status_code == 202
        assert await all_jobs(queue_db) == []
        assert await delivery_ids(queue_db) == ["d-x"]

    async def test_response_does_not_wait_for_a_build(
        self, queue_db: Factory, client: AsyncClient
    ) -> None:
        """Even a pipeline that would hang forever cannot delay the ack."""
        service = MagicMock()
        service.validate_webhook_signature = MagicMock()
        service.create_preview = AsyncMock(side_effect=asyncio.Event().wait)
        body = _pr_body()
        with patch("app.routers.webhook.get_github_service", return_value=service):
            async with client:
                response = await asyncio.wait_for(
                    client.post(
                        "/webhook",
                        content=body,
                        headers=signed_headers("pull_request", body),
                    ),
                    timeout=5,
                )
        assert response.status_code == 202
        service.create_preview.assert_not_awaited()
        assert not hasattr(webhook, "_background_tasks")

    async def test_enqueue_failure_rolls_back_the_delivery(
        self, queue_db: Factory, client: AsyncClient, github: Any
    ) -> None:
        """Delivery and jobs commit together: a failed enqueue leaves no
        delivery row, so GitHub's redelivery is accepted, not a 409."""
        body = _pr_body()
        headers = signed_headers("pull_request", body, "d-retry")
        with patch.object(jobs, "enqueue", AsyncMock(side_effect=RuntimeError("db"))):
            async with AsyncClient(
                transport=ASGITransport(app=_app()), base_url="http://t"
            ) as failing:
                with pytest.raises(RuntimeError):
                    await failing.post("/webhook", content=body, headers=headers)
        assert await delivery_ids(queue_db) == []

        async with client:
            retry = await client.post("/webhook", content=body, headers=headers)
        assert retry.status_code == 202
        assert len(await all_jobs(queue_db)) == 1

    async def test_handle_pull_request_without_session_commits_itself(
        self, queue_db: Factory, github: Any
    ) -> None:
        from app.schemas import WebhookEvent

        event = WebhookEvent(
            event_type="pull_request",
            action="opened",
            repository_full_name="o/r",
            pr_number=3,
            branch="b",
            commit_sha="s",
        )
        result = await webhook.handle_pull_request(event)
        assert result == {"status": "queued", "message": "upsert job queued"}
        [job] = await all_jobs(queue_db)
        assert (job.pr_number, job.sha, job.delivery_id) == (3, "s", None)


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(webhook.router)
    return app


async def test_invalid_json_is_400_and_records_nothing(
    queue_db: Factory, client: AsyncClient, github: Any
) -> None:
    body = b"{not json"
    async with client:
        response = await client.post(
            "/webhook", content=body, headers=signed_headers("pull_request", body, "j")
        )
    assert response.status_code == 400
    assert await delivery_ids(queue_db) == []


class TestDurableReplay:
    async def test_duplicate_delivery_is_409_and_enqueues_once(
        self, queue_db: Factory, client: AsyncClient, github: Any
    ) -> None:
        body = _pr_body()
        headers = signed_headers("pull_request", body, "same")
        async with client:
            first = await client.post("/webhook", content=body, headers=headers)
            replay = await client.post("/webhook", content=body, headers=headers)
        assert (first.status_code, replay.status_code) == (202, 409)
        assert replay.json()["detail"] == "Duplicate delivery rejected"
        assert len(await all_jobs(queue_db)) == 1

    async def test_replay_survives_a_restart(
        self, queue_db: Factory, github: Any
    ) -> None:
        """The cache is the database: a fresh app (new process) still
        rejects a delivery the previous one accepted."""
        body = _pr_body()
        headers = signed_headers("pull_request", body, "persisted")
        async with AsyncClient(
            transport=ASGITransport(app=_app()), base_url="http://t"
        ) as before:
            assert (await before.post("/webhook", content=body, headers=headers)).status_code == 202
        async with AsyncClient(
            transport=ASGITransport(app=_app()), base_url="http://t"
        ) as after:
            assert (await after.post("/webhook", content=body, headers=headers)).status_code == 409

    async def test_non_pr_events_are_replay_protected_too(
        self, queue_db: Factory, client: AsyncClient, github: Any
    ) -> None:
        body = b'{"action": "completed"}'
        headers = signed_headers("workflow_run", body, "wf-1")
        async with client:
            first = await client.post("/webhook", content=body, headers=headers)
            replay = await client.post("/webhook", content=body, headers=headers)
        assert (first.status_code, replay.status_code) == (200, 409)

    async def test_prune_deliveries_removes_only_expired_rows(
        self, queue_db: Factory
    ) -> None:
        old = datetime.now(timezone.utc) - timedelta(hours=25)
        async with queue_db() as session:
            session.add(Delivery(delivery_id="old", received_at=old))
            session.add(Delivery(delivery_id="fresh"))
            await session.commit()
        async with queue_db() as session:
            assert await jobs.prune_deliveries(session) == 1
            await session.commit()
        assert await delivery_ids(queue_db) == ["fresh"]
        async with queue_db() as session:
            assert await jobs.prune_deliveries(session, older_than=timedelta(0)) == 1
            await session.commit()


class TestInstallationEnqueue:
    async def test_deleted_installation_enqueues_destroy_jobs(
        self, queue_db: Factory, client: AsyncClient, github: Any
    ) -> None:
        from types import SimpleNamespace

        docker = MagicMock()
        docker.list_preview_records = AsyncMock(
            return_value=[
                SimpleNamespace(repository="acme/web", pr_number=1),
                SimpleNamespace(repository="other/x", pr_number=2),
            ]
        )
        docker.labeled_pr_numbers = AsyncMock(return_value={1, 5})
        body = json.dumps(
            {
                "action": "deleted",
                "installation": {"id": 9, "account": {"login": "acme"}},
                "repositories": [{"full_name": "acme/web"}],
            }
        ).encode()
        with patch("app.routers.webhook.DockerService", return_value=docker):
            async with client:
                response = await client.post(
                    "/webhook",
                    content=body,
                    headers=signed_headers("installation", body, "inst-1"),
                )
        assert response.status_code == 200
        assert "teardown scheduled" in response.json()["message"]
        jobs_ = await all_jobs(queue_db)
        assert [(j.kind, j.repository, j.pr_number, j.delivery_id) for j in jobs_] == [
            ("destroy", "acme/web", 1, "inst-1"),
            ("destroy", "acme/web", 5, "inst-1"),
        ]
        github.teardown_preview.assert_not_awaited()

    async def test_slow_label_discovery_is_bounded(
        self, queue_db: Factory, caplog: pytest.LogCaptureFixture
    ) -> None:
        from types import SimpleNamespace

        docker = MagicMock()
        docker.list_preview_records = AsyncMock(
            return_value=[SimpleNamespace(repository="acme/web", pr_number=1)]
        )
        docker.labeled_pr_numbers = AsyncMock(side_effect=asyncio.Event().wait)
        with (
            patch("app.routers.webhook.DockerService", return_value=docker),
            patch.object(webhook, "LABEL_DISCOVERY_TIMEOUT_SECONDS", 0.05),
        ):
            async with queue_db() as session:
                count = await webhook.enqueue_installation_teardowns(
                    session, ["acme/web"], None
                )
                await session.commit()
        assert count == 1
        assert [j.pr_number for j in await all_jobs(queue_db)] == [1]
        assert any("discovery failed" in r.getMessage() for r in caplog.records)

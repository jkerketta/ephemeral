"""Missed events (fixes R8): ``reopened`` queues a preview upsert; removing
the app (``installation.deleted``/``suspend``) or repos from it
(``installation_repositories.removed``) queues a ``destroy`` job per
affected preview while the event is still acknowledged with 200."""

from __future__ import annotations

import hashlib
import hmac
import uuid
import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from queue_helpers import all_jobs, queue_db  # noqa: F401 - fixture

from app.routers import webhook
from app.routers.webhook import (
    enqueue_installation_teardowns,
    handle_pull_request,
    parse_webhook_event,
)
from app.schemas import WebhookEvent

pytestmark = pytest.mark.usefixtures("queue_db")

SECRET = b"test-secret-for-hmac"


def _headers(event: str, body: bytes) -> dict[str, str]:
    sig = hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    return {
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": f"sha256={sig}",
        "X-GitHub-Delivery": str(uuid.uuid4()),
        "Content-Type": "application/json",
    }


@pytest.fixture
def client_factory():  # type: ignore[no-untyped-def]
    def _make() -> AsyncClient:
        app = FastAPI()
        app.include_router(webhook.router)
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")

    return _make


class TestParsing:
    def test_installation_deleted_with_repositories(self) -> None:
        event = parse_webhook_event(
            "installation",
            {
                "action": "deleted",
                "installation": {"id": 5, "account": {"login": "Acme"}},
                "repositories": [
                    {"full_name": "Acme/web"},
                    {"full_name": "Acme/api"},
                    {"name": "no-full-name"},
                    "junk",
                ],
            },
        )
        assert event.installation_id == 5
        assert event.account_login == "Acme"
        assert event.repositories == ["Acme/web", "Acme/api"]

    def test_installation_without_repositories_key(self) -> None:
        event = parse_webhook_event(
            "installation",
            {"action": "deleted", "installation": {"id": 5}},
        )
        assert event.repositories is None
        assert event.account_login is None

    def test_installation_repositories_removed(self) -> None:
        event = parse_webhook_event(
            "installation_repositories",
            {
                "action": "removed",
                "installation": {"id": 5, "account": {"login": "acme"}},
                "repositories_added": [{"full_name": "acme/new"}],
                "repositories_removed": [{"full_name": "acme/old"}],
            },
        )
        assert event.repositories == ["acme/old"]

    def test_pull_request_events_are_backward_compatible(self) -> None:
        event = parse_webhook_event(
            "pull_request",
            {
                "action": "reopened",
                "pull_request": {"number": 3, "head": {"ref": "m", "sha": "s"}},
                "repository": {"full_name": "o/r"},
            },
        )
        assert (event.pr_number, event.repositories) == (3, None)


class TestReopened:
    @pytest.mark.asyncio
    async def test_reopened_queues_upsert(self, queue_db) -> None:  # type: ignore[no-untyped-def]
        event = WebhookEvent(
            event_type="pull_request",
            action="reopened",
            repository_full_name="owner/repo",
            pr_number=4,
            branch="b",
            commit_sha="s",
        )
        result = await handle_pull_request(event)
        assert result["status"] == "queued"
        [job] = await all_jobs(queue_db)
        assert (job.kind, job.repository, job.pr_number, job.branch, job.sha) == (
            "upsert", "owner/repo", 4, "b", "s",
        )


def _records(*pairs: tuple[str, int]) -> list[SimpleNamespace]:
    return [SimpleNamespace(repository=r, pr_number=n) for r, n in pairs]


class TestEnqueueInstallationTeardowns:
    async def _run(  # type: ignore[no-untyped-def]
        self, queue_db, docker: MagicMock, repositories, account
    ) -> tuple[int, list[tuple[str, str, int]]]:
        with patch("app.routers.webhook.DockerService", return_value=docker):
            async with queue_db() as session:
                count = await enqueue_installation_teardowns(
                    session, repositories, account
                )
                await session.commit()
        jobs = [(j.kind, j.repository, j.pr_number) for j in await all_jobs(queue_db)]
        return count, jobs

    @pytest.mark.asyncio
    async def test_listed_repos_rows_and_labels(self, queue_db) -> None:  # type: ignore[no-untyped-def]
        docker = MagicMock()
        docker.list_preview_records = AsyncMock(
            return_value=_records(("Acme/web", 1), ("acme/web", 2), ("Acme/other", 9))
        )
        # PR 1 is also labeled (deduped); PR 3 has no row (label-only).
        docker.labeled_pr_numbers = AsyncMock(return_value={1, 3})

        count, jobs = await self._run(queue_db, docker, ["ACME/web"], "acme")

        assert count == 3
        assert sorted(jobs) == [
            ("destroy", "ACME/web", 3),
            ("destroy", "Acme/web", 1),
            ("destroy", "acme/web", 2),
        ]

    @pytest.mark.asyncio
    async def test_owner_fallback_when_no_repositories(self, queue_db) -> None:  # type: ignore[no-untyped-def]
        docker = MagicMock()
        docker.list_preview_records = AsyncMock(
            return_value=_records(("Acme/web", 1), ("acmex/web", 2), ("other/acme", 3))
        )
        docker.labeled_pr_numbers = AsyncMock()

        count, jobs = await self._run(queue_db, docker, None, "ACME")

        assert count == 1
        assert jobs == [("destroy", "Acme/web", 1)]
        docker.labeled_pr_numbers.assert_not_called()

    @pytest.mark.asyncio
    async def test_label_discovery_failure_keeps_db_targets(self, queue_db) -> None:  # type: ignore[no-untyped-def]
        docker = MagicMock()
        docker.list_preview_records = AsyncMock(
            return_value=_records(("o/a", 1), ("o/a", 2), ("o/a", 3))
        )
        docker.labeled_pr_numbers = AsyncMock(side_effect=RuntimeError("no daemon"))

        count, jobs = await self._run(queue_db, docker, ["o/a"], None)

        assert count == 3
        assert [pr for _k, _r, pr in jobs] == [1, 2, 3]


class TestInstallationWebhooks:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["deleted", "suspend"])
    async def test_deleted_or_suspended_queues_teardown(
        self, client_factory, action: str  # type: ignore[no-untyped-def]
    ) -> None:
        body = json.dumps(
            {
                "action": action,
                "installation": {"id": 9, "account": {"login": "acme"}},
                "repositories": [{"full_name": "acme/web"}],
            }
        ).encode()
        teardown = AsyncMock(return_value=1)
        with patch(
            "app.routers.webhook.enqueue_installation_teardowns", teardown
        ):
            async with client_factory() as client:
                response = await client.post(
                    "/webhook", content=body, headers=_headers("installation", body)
                )

        assert response.status_code == 200
        assert response.json()["status"] == "processed"
        assert "teardown scheduled" in response.json()["message"]
        teardown.assert_awaited_once_with(ANY, ["acme/web"], "acme", ANY)

    @pytest.mark.asyncio
    async def test_deleted_without_any_target_is_a_noop(
        self, client_factory  # type: ignore[no-untyped-def]
    ) -> None:
        body = json.dumps({"action": "deleted", "installation": {"id": 9}}).encode()
        teardown = AsyncMock()
        with patch(
            "app.routers.webhook.enqueue_installation_teardowns", teardown
        ):
            async with client_factory() as client:
                response = await client.post(
                    "/webhook", content=body, headers=_headers("installation", body)
                )
        assert response.status_code == 200
        assert "nothing to tear down" in response.json()["message"]
        teardown.assert_not_called()

    @pytest.mark.asyncio
    async def test_unsuspend_is_ignored(self, client_factory) -> None:  # type: ignore[no-untyped-def]
        body = json.dumps(
            {"action": "unsuspend", "installation": {"id": 9}}
        ).encode()
        async with client_factory() as client:
            response = await client.post(
                "/webhook", content=body, headers=_headers("installation", body)
            )
        assert response.status_code == 200
        assert response.json()["status"] == "ignored"

    @pytest.mark.asyncio
    async def test_repositories_removed_queues_teardown(
        self, client_factory  # type: ignore[no-untyped-def]
    ) -> None:
        body = json.dumps(
            {
                "action": "removed",
                "installation": {"id": 9, "account": {"login": "acme"}},
                "repositories_removed": [
                    {"full_name": "acme/a"},
                    {"full_name": "acme/b"},
                ],
            }
        ).encode()
        teardown = AsyncMock(return_value=2)
        with patch(
            "app.routers.webhook.enqueue_installation_teardowns", teardown
        ):
            async with client_factory() as client:
                response = await client.post(
                    "/webhook",
                    content=body,
                    headers=_headers("installation_repositories", body),
                )

        assert response.status_code == 200
        assert response.json()["event_type"] == "installation_repositories"
        assert "2 removed repo(s)" in response.json()["message"]
        # Only the removed repos — never the whole account.
        teardown.assert_awaited_once_with(ANY, ["acme/a", "acme/b"], None, ANY)

    @pytest.mark.asyncio
    async def test_repositories_removed_empty(self, client_factory) -> None:  # type: ignore[no-untyped-def]
        body = json.dumps(
            {"action": "removed", "installation": {"id": 9}, "repositories_removed": []}
        ).encode()
        async with client_factory() as client:
            response = await client.post(
                "/webhook",
                content=body,
                headers=_headers("installation_repositories", body),
            )
        assert response.status_code == 200
        assert response.json()["message"] == "No removed repositories"

    @pytest.mark.asyncio
    async def test_repositories_added_is_ignored(self, client_factory) -> None:  # type: ignore[no-untyped-def]
        body = json.dumps(
            {
                "action": "added",
                "installation": {"id": 9},
                "repositories_added": [{"full_name": "acme/a"}],
            }
        ).encode()
        async with client_factory() as client:
            response = await client.post(
                "/webhook",
                content=body,
                headers=_headers("installation_repositories", body),
            )
        assert response.status_code == 200
        assert response.json()["status"] == "ignored"

    @pytest.mark.asyncio
    async def test_unknown_event_still_ignored(self, client_factory) -> None:  # type: ignore[no-untyped-def]
        body = b'{"action": "whatever"}'
        async with client_factory() as client:
            response = await client.post(
                "/webhook", content=body, headers=_headers("star", body)
            )
        assert response.status_code == 200
        assert response.json()["status"] == "ignored"

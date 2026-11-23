"""Missed events (fixes R8): ``reopened`` creates a preview; removing the
app (``installation.deleted``/``suspend``) or repos from it
(``installation_repositories.removed``) tears previews down in a tracked
background task while the event is still acknowledged with 200."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.routers import webhook
from app.routers.webhook import (
    handle_pull_request,
    parse_webhook_event,
    teardown_installation_previews,
)
from app.schemas import WebhookEvent

SECRET = b"test-secret-for-hmac"


def _headers(event: str, body: bytes) -> dict[str, str]:
    sig = hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    return {
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": f"sha256={sig}",
        "Content-Type": "application/json",
    }


@pytest.fixture(autouse=True)
def _clean_background_tasks() -> Iterator[None]:
    yield
    for task in list(webhook._background_tasks):
        if not task.done():
            task.cancel()
    webhook._background_tasks.clear()


@pytest.fixture
def client_factory():  # type: ignore[no-untyped-def]
    def _make() -> AsyncClient:
        app = FastAPI()
        app.include_router(webhook.router)
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")

    return _make


async def _drain() -> None:
    pending = [t for t in list(webhook._background_tasks) if not t.done()]
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending), timeout=5)


def _session_ctx() -> tuple[MagicMock, AsyncMock]:
    ctx = MagicMock()
    session = AsyncMock()
    ctx.return_value.__aenter__ = AsyncMock(return_value=session)
    ctx.return_value.__aexit__ = AsyncMock(return_value=False)
    return ctx, session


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
    async def test_reopened_creates_preview(self) -> None:
        event = WebhookEvent(
            event_type="pull_request",
            action="reopened",
            repository_full_name="owner/repo",
            pr_number=4,
            branch="b",
            commit_sha="s",
        )
        github = MagicMock()
        github.create_preview = AsyncMock(return_value={"status": "created"})
        ctx, session = _session_ctx()
        with (
            patch("app.routers.webhook.get_github_service", return_value=github),
            patch("app.routers.webhook.async_session", ctx),
            patch("app.routers.webhook.DockerService", return_value=MagicMock()),
        ):
            result = await handle_pull_request(event)
        assert result["status"] == "created"
        github.create_preview.assert_awaited_once()
        assert github.create_preview.call_args.args[:5] == (
            "owner", "repo", 4, "b", "s",
        )


def _records(*pairs: tuple[str, int]) -> list[SimpleNamespace]:
    return [SimpleNamespace(repository=r, pr_number=n) for r, n in pairs]


class TestTeardownInstallationPreviews:
    def _patches(self, docker: MagicMock, github: MagicMock):  # type: ignore[no-untyped-def]
        ctx, session = _session_ctx()
        self.session = session
        return (
            patch("app.routers.webhook.get_github_service", return_value=github),
            patch("app.routers.webhook.async_session", ctx),
            patch("app.routers.webhook.DockerService", return_value=docker),
        )

    @pytest.mark.asyncio
    async def test_listed_repos_rows_and_labels(self) -> None:
        docker = MagicMock()
        docker.list_preview_records = AsyncMock(
            return_value=_records(("Acme/web", 1), ("acme/web", 2), ("Acme/other", 9))
        )
        # PR 1 is also labeled (deduped); PR 3 has no row (label-only).
        docker.labeled_pr_numbers = AsyncMock(return_value={1, 3})
        github = MagicMock()
        github.teardown_preview = AsyncMock(return_value={"status": "torn_down"})

        p1, p2, p3 = self._patches(docker, github)
        with p1, p2, p3:
            count = await teardown_installation_previews(["ACME/web"], "acme")

        calls = sorted(c.args[:3] for c in github.teardown_preview.call_args_list)
        assert calls == [
            ("ACME", "web", 3),
            ("Acme", "web", 1),
            ("acme", "web", 2),
        ]
        assert count == 3
        assert self.session.commit.await_count == 3

    @pytest.mark.asyncio
    async def test_owner_fallback_when_no_repositories(self) -> None:
        docker = MagicMock()
        docker.list_preview_records = AsyncMock(
            return_value=_records(("Acme/web", 1), ("acmex/web", 2), ("other/acme", 3))
        )
        docker.labeled_pr_numbers = AsyncMock()
        github = MagicMock()
        github.teardown_preview = AsyncMock(return_value={"status": "torn_down"})

        p1, p2, p3 = self._patches(docker, github)
        with p1, p2, p3:
            count = await teardown_installation_previews(None, "ACME")

        assert count == 1
        github.teardown_preview.assert_awaited_once()
        assert github.teardown_preview.call_args.args[:3] == ("Acme", "web", 1)
        docker.labeled_pr_numbers.assert_not_called()

    @pytest.mark.asyncio
    async def test_failures_do_not_stop_the_rest(self) -> None:
        docker = MagicMock()
        docker.list_preview_records = AsyncMock(
            return_value=_records(("o/a", 1), ("o/a", 2), ("o/a", 3))
        )
        docker.labeled_pr_numbers = AsyncMock(side_effect=RuntimeError("no daemon"))
        github = MagicMock()
        github.teardown_preview = AsyncMock(
            side_effect=[
                RuntimeError("boom"),
                {"status": "failed"},
                {"status": "torn_down"},
            ]
        )

        p1, p2, p3 = self._patches(docker, github)
        with p1, p2, p3:
            count = await teardown_installation_previews(["o/a"], None)

        assert github.teardown_preview.await_count == 3
        assert count == 1
        self.session.rollback.assert_awaited_once()


class TestInstallationWebhooks:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["deleted", "suspend"])
    async def test_deleted_or_suspended_schedules_teardown(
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
            "app.routers.webhook.teardown_installation_previews", teardown
        ):
            async with client_factory() as client:
                response = await client.post(
                    "/webhook", content=body, headers=_headers("installation", body)
                )
                await _drain()

        assert response.status_code == 200
        assert response.json()["status"] == "processed"
        assert "teardown scheduled" in response.json()["message"]
        teardown.assert_awaited_once_with(["acme/web"], "acme")

    @pytest.mark.asyncio
    async def test_deleted_without_any_target_is_a_noop(
        self, client_factory  # type: ignore[no-untyped-def]
    ) -> None:
        body = json.dumps({"action": "deleted", "installation": {"id": 9}}).encode()
        teardown = AsyncMock()
        with patch(
            "app.routers.webhook.teardown_installation_previews", teardown
        ):
            async with client_factory() as client:
                response = await client.post(
                    "/webhook", content=body, headers=_headers("installation", body)
                )
        assert response.status_code == 200
        assert "nothing to tear down" in response.json()["message"]
        teardown.assert_not_called()
        assert not webhook._background_tasks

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
    async def test_repositories_removed_schedules_teardown(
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
            "app.routers.webhook.teardown_installation_previews", teardown
        ):
            async with client_factory() as client:
                response = await client.post(
                    "/webhook",
                    content=body,
                    headers=_headers("installation_repositories", body),
                )
                await _drain()

        assert response.status_code == 200
        assert response.json()["event_type"] == "installation_repositories"
        assert "2 removed repo(s)" in response.json()["message"]
        # Only the removed repos — never the whole account.
        teardown.assert_awaited_once_with(["acme/a", "acme/b"], None)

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

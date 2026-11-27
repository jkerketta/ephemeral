"""W2.4: the fork label is re-verified at build time from the issue events
API; the webhook-time ``labeled`` check is no longer the only gate.

End-to-end cases drive ``create_preview`` with the real
``build_authorization_refusal`` and the real ``is_maintainer`` (its HTTP
call faked per login), so a triage-role labeler is refused exactly as
GitHub reports it (``permission: read``, ``role_name: triage``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pipeline_helpers import wire_pipeline
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.database import init_db
from app.services import policy
from app.services.docker import DockerService
from app.services.github import (
    ISSUE_EVENTS_MAX_PAGES,
    GitHubAPIError,
    GitHubService,
)
from app.services.policy import (
    build_authorization_refusal,
    latest_label_event,
    pr_is_fork,
)

LABEL = "ephemeral:preview"
SHA = "1" * 40
ROLES = {
    "maint": {"permission": "write", "role_name": "maintain"},
    "admin": {"permission": "admin", "role_name": "admin"},
    "triager": {"permission": "read", "role_name": "triage"},
    "author": {"permission": "read", "role_name": "read"},
}


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"github_app_id": "1", "github_webhook_secret": "s",
                            "fork_prs": "label", "fork_label": LABEL}
    base.update(kw)
    return Settings(**base)


def _fork_pr(labels: list[str] | None = None, head: Any = "evil/repo") -> dict[str, Any]:
    head_repo = {"full_name": head} if isinstance(head, str) else head
    return {
        "number": 7,
        "head": {"repo": head_repo},
        "labels": [{"name": name} for name in (labels if labels is not None else [LABEL])],
    }


def _ev(kind: str, login: str | None, eid: int, label: str = LABEL) -> dict[str, Any]:
    return {
        "id": eid,
        "event": kind,
        "actor": {"login": login} if login else None,
        "label": {"name": label},
        "created_at": f"2026-11-2{eid % 10}T10:00:00Z",
    }


class _PermissionClient:
    """Fake httpx.AsyncClient for the collaborator-permission lookup."""

    async def __aenter__(self) -> "_PermissionClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        login = url.rsplit("/collaborators/", 1)[1].split("/", 1)[0]
        if login not in ROLES:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=ROLES[login])


@pytest.fixture(autouse=True)
def _fake_permissions() -> Any:
    with patch("app.services.policy.httpx.AsyncClient", lambda: _PermissionClient()):
        yield


@pytest.fixture
def sessions(tmp_path: Path) -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'f.db'}", poolclass=NullPool
    )
    asyncio.run(init_db(engine))
    return async_sessionmaker(engine, expire_on_commit=False)


async def _build(
    sessions: Any,
    tmp_path: Path,
    *,
    pr: Any,
    events: Any,
    settings: Settings | None = None,
) -> tuple[dict[str, Any], DockerService, GitHubService]:
    service = GitHubService(settings or _settings())
    service.notifier = AsyncMock()
    async with sessions() as db:
        docker = DockerService(settings=service._settings, db_session=db)
        wire_pipeline(service, docker, tmp_path)
        service.get_pr_details = (  # type: ignore[method-assign]
            AsyncMock(side_effect=pr) if isinstance(pr, Exception) else AsyncMock(return_value=pr)
        )
        service.get_issue_events = (  # type: ignore[method-assign]
            AsyncMock(side_effect=events)
            if isinstance(events, Exception)
            else AsyncMock(return_value=events)
        )
        result = await service.create_preview(
            "acme", "web", 7, "feat", SHA, docker_service=docker
        )
    return result, docker, service


class TestBuildTimeCheck:
    async def test_triage_labeler_then_synchronize_does_not_build(
        self, sessions, tmp_path: Path
    ) -> None:
        """The label survived (webhook check skipped / bypassed); a later
        push must still not build a triage user's label."""
        result, docker, service = await _build(
            sessions, tmp_path, pr=_fork_pr(), events=[_ev("labeled", "triager", 1)]
        )
        assert result["status"] == "refused"
        assert "waiting for a maintainer to apply the 'ephemeral:preview' label" in result["message"]
        assert "triager" in result["message"] and "@" not in result["message"]
        docker.fetch_pr_head.assert_not_awaited()
        docker.compose_build.assert_not_awaited()
        service.notifier.failed.assert_awaited_once()

    @pytest.mark.parametrize("login", ["maint", "admin"])
    async def test_maintainer_labeler_builds(self, sessions, tmp_path: Path, login: str) -> None:
        result, docker, _ = await _build(
            sessions, tmp_path, pr=_fork_pr(), events=[_ev("labeled", login, 1)]
        )
        assert result["status"] == "created"
        docker.compose_build.assert_awaited_once()

    async def test_events_api_error_does_not_build(self, sessions, tmp_path: Path) -> None:
        result, docker, _ = await _build(
            sessions, tmp_path, pr=_fork_pr(), events=GitHubAPIError("boom", 502)
        )
        assert result["status"] == "refused"
        assert "GitHub API error" in result["message"]
        docker.fetch_pr_head.assert_not_awaited()

    async def test_pr_lookup_error_does_not_build(self, sessions, tmp_path: Path) -> None:
        result, docker, _ = await _build(
            sessions, tmp_path, pr=httpx.ConnectError("down"), events=[]
        )
        assert result["status"] == "refused"
        assert "could not verify the pull request's origin" in result["message"]
        docker.fetch_pr_head.assert_not_awaited()

    async def test_removed_and_readded_by_non_maintainer_does_not_build(
        self, sessions, tmp_path: Path
    ) -> None:
        events = [
            _ev("labeled", "maint", 1),
            _ev("unlabeled", "triager", 2),
            _ev("labeled", "triager", 3),
        ]
        result, docker, _ = await _build(sessions, tmp_path, pr=_fork_pr(), events=events)
        assert result["status"] == "refused"
        assert "triager" in result["message"]
        docker.compose_build.assert_not_awaited()

    async def test_non_collaborator_is_refused(self, sessions, tmp_path: Path) -> None:
        result, _, _ = await _build(
            sessions, tmp_path, pr=_fork_pr(), events=[_ev("labeled", "stranger", 1)]
        )
        assert result["status"] == "refused"

    async def test_same_repo_pr_skips_the_events_lookup(self, sessions, tmp_path: Path) -> None:
        result, _, service = await _build(
            sessions, tmp_path, pr=_fork_pr(labels=[], head="acme/web"), events=[]
        )
        assert result["status"] == "created"
        service.get_issue_events.assert_not_awaited()

    async def test_allow_policy_skips_every_lookup(self, sessions, tmp_path: Path) -> None:
        result, _, service = await _build(
            sessions, tmp_path, pr=_fork_pr(labels=[]), events=[],
            settings=_settings(fork_prs="allow"),
        )
        assert result["status"] == "created"
        service.get_pr_details.assert_not_awaited()

    async def test_deny_policy_refuses_forks_at_build_time(self, sessions, tmp_path: Path) -> None:
        result, _, _ = await _build(
            sessions, tmp_path, pr=_fork_pr(), events=[_ev("labeled", "maint", 1)],
            settings=_settings(fork_prs="deny"),
        )
        assert result["status"] == "refused"
        assert "EPHEMERAL_FORK_PRS=deny" in result["message"]


class TestPolicyFunction:
    def _github(self, pr: Any, events: Any = ()) -> MagicMock:
        github = MagicMock()
        github.get_pr_details = AsyncMock(return_value=pr)
        github.get_issue_events = AsyncMock(return_value=list(events))
        return github

    async def _refusal(self, github: Any, **kw: Any) -> str | None:
        with patch.object(policy, "is_maintainer", AsyncMock(side_effect=lambda g, o, r, login: login == "maint")):
            return await build_authorization_refusal(github, "acme", "web", 7, _settings(**kw))

    async def test_label_currently_absent(self) -> None:
        github = self._github(_fork_pr(labels=["other"]))
        assert await self._refusal(github) == (
            "waiting for a maintainer to apply the 'ephemeral:preview' label"
        )
        github.get_issue_events.assert_not_awaited()

    async def test_no_label_event_at_all(self) -> None:
        github = self._github(_fork_pr(), [_ev("labeled", "maint", 1, label="bug")])
        assert "waiting for a maintainer" in (await self._refusal(github) or "")

    async def test_latest_event_is_a_removal(self) -> None:
        github = self._github(
            _fork_pr(), [_ev("labeled", "maint", 1), _ev("unlabeled", "maint", 2)]
        )
        assert "waiting for a maintainer" in (await self._refusal(github) or "")

    async def test_ghost_actor_is_refused(self) -> None:
        github = self._github(_fork_pr(), [_ev("labeled", None, 1)])
        assert "no longer exists" in (await self._refusal(github) or "")

    async def test_label_case_and_space_insensitive(self) -> None:
        github = self._github(
            _fork_pr(labels=[" Ephemeral:Preview "]),
            [_ev("labeled", "maint", 1, label="EPHEMERAL:preview")],
        )
        assert await self._refusal(github) is None

    async def test_deleted_fork_counts_as_fork(self) -> None:
        github = self._github(_fork_pr(head=None), [_ev("labeled", "triager", 1)])
        assert "triager" in (await self._refusal(github) or "")

    def test_pr_is_fork(self) -> None:
        assert pr_is_fork(_fork_pr(head="ACME/Web"), "acme", "web") is False
        assert pr_is_fork(_fork_pr(head="evil/web"), "acme", "web") is True
        assert pr_is_fork({"head": {"repo": None}}, "acme", "web") is True
        assert pr_is_fork({"head": None}, "acme", "web") is True
        assert pr_is_fork("garbage", "acme", "web") is True

    def test_latest_event_ignores_page_order(self) -> None:
        """Out-of-order pages must never let an old add hide a removal."""
        events = [
            _ev("labeled", "triager", 3),
            _ev("labeled", "maint", 1),
            _ev("unlabeled", "x", 2),
            {"event": "labeled", "label": "garbage"},
            "not-a-dict",
        ]
        latest = latest_label_event(events, LABEL)  # type: ignore[arg-type]
        assert latest is not None and latest["actor"]["login"] == "triager"

    def test_same_timestamp_orders_by_id(self) -> None:
        a = {**_ev("labeled", "maint", 1), "created_at": "2026-11-26T10:00:00Z"}
        b = {**_ev("unlabeled", "maint", 2), "created_at": "2026-11-26T10:00:00Z"}
        assert latest_label_event([b, a], LABEL)["event"] == "unlabeled"  # type: ignore[index]
        c = {**a, "id": True}  # bool ids never count as ids
        assert latest_label_event([c], LABEL)["event"] == "labeled"  # type: ignore[index]

    def test_no_matching_events(self) -> None:
        assert latest_label_event([], LABEL) is None


class _PagedClient:
    def __init__(self, pages: list[Any], seen: list[dict[str, Any]]) -> None:
        self._pages = pages
        self._seen = seen

    async def __aenter__(self) -> "_PagedClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def get(self, url: str, *, headers: Any, params: dict[str, Any]) -> httpx.Response:
        self._seen.append({"url": url, **params})
        page = self._pages[params["page"] - 1]
        if isinstance(page, httpx.Response):
            return page
        return httpx.Response(200, json=page)


class TestIssueEventsPagination:
    def _service(self) -> GitHubService:
        service = GitHubService(_settings(github_api_base_url="https://api.test"))
        service._get_token_for_repo = AsyncMock(return_value=("tok", 1))  # type: ignore[method-assign]
        return service

    async def _events(self, pages: list[Any]) -> tuple[Any, list[dict[str, Any]]]:
        seen: list[dict[str, Any]] = []
        with patch("app.services.github.httpx.AsyncClient", lambda: _PagedClient(pages, seen)):
            return await self._service().get_issue_events("acme", "web", 7), seen

    async def test_follows_pages_until_a_short_one(self) -> None:
        full = [{"id": i} for i in range(100)]
        events, seen = await self._events([full, [{"id": 100}, "junk"]])
        assert len(events) == 101
        assert seen[0] == {
            "url": "https://api.test/repos/acme/web/issues/7/events",
            "per_page": 100, "page": 1,
        }
        assert [s["page"] for s in seen] == [1, 2]

    async def test_non_200_raises(self) -> None:
        with pytest.raises(GitHubAPIError) as excinfo:
            await self._events([httpx.Response(403, json={})])
        assert excinfo.value.status_code == 403

    async def test_non_list_payload_raises(self) -> None:
        with pytest.raises(GitHubAPIError, match="not a list"):
            await self._events([{"message": "weird"}])

    async def test_cap_reached_is_an_error(self) -> None:
        full = [{"id": i} for i in range(100)]
        with pytest.raises(GitHubAPIError, match="too long to verify"):
            await self._events([full] * ISSUE_EVENTS_MAX_PAGES)

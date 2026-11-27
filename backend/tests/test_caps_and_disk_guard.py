"""C3: disk guard, MAX_PREVIEWS cap, last_push_at and build/teardown
metrics in ``GitHubService.create_preview`` / ``teardown_preview``."""

from __future__ import annotations

import asyncio
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pipeline_helpers import wire_pipeline
from prometheus_client import REGISTRY
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.database import init_db
from app.models import PreviewEnvironment
from app.services import docker as docker_module
from app.services.docker import (
    DockerService,
    DockerServiceError,
    disk_free_gb,
    disk_guard_reason,
)
from app.services.github import GitHubService

REPO = "owner/repo"
SHA1, SHA2 = "1" * 40, "2" * 40
GB = 1024**3


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _settings(**kw: Any) -> Settings:
    # model_copy: conftest sets EPHEMERAL_MIN_FREE_GB, and pydantic-settings
    # rejects an init kwarg for a field the env already supplies by alias.
    return Settings(github_app_id="1", github_webhook_secret="s").model_copy(
        update=kw
    )


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_module, "_SUBPROCESS_HOME", str(tmp_path / "home"))


@pytest.fixture
def sessions(tmp_path: Path) -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'caps.db'}", poolclass=NullPool
    )
    asyncio.run(init_db(engine))
    return async_sessionmaker(engine, expire_on_commit=False)


def _free(gb: float):
    return patch.object(
        docker_module.shutil,
        "disk_usage",
        return_value=SimpleNamespace(total=100 * GB, used=0, free=int(gb * GB)),
    )


async def _seed(sessions, pr: int, status: str, repo: str = REPO, **kw: Any) -> None:
    async with sessions() as db:
        db.add(PreviewEnvironment(
            pr_number=pr, repository=repo, branch="b", commit_sha=SHA1,
            status=status, **kw,
        ))
        await db.commit()


async def _rows(sessions) -> dict[int, PreviewEnvironment]:
    async with sessions() as db:
        rows = (await db.execute(select(PreviewEnvironment))).scalars().all()
    return {r.pr_number: r for r in rows}


async def _create(
    settings: Settings, sessions, tmp_path: Path, pr: int = 42, sha: str = SHA1,
    **kwargs: Any,
):
    service = GitHubService(settings)
    service.notifier = AsyncMock()
    async with sessions() as db:
        docker = DockerService(settings=settings, db_session=db)
        wire_pipeline(service, docker, tmp_path)
        # Real cap query against the test DB.
        del docker.count_active_previews
        result = await service.create_preview(
            "owner", "repo", pr, "main", sha, docker_service=docker, **kwargs
        )
    return result, service, docker


# --- disk guard helpers ---------------------------------------------------


class TestDiskGuardReason:
    def test_low_disk_reason(self) -> None:
        with _free(3.25):
            reason = disk_guard_reason(_settings(min_free_gb=10))
        assert reason == "host disk low: 3.2 GB free (< 10 GB); preview not built"

    def test_enough_disk(self) -> None:
        with _free(50):
            assert disk_guard_reason(_settings(min_free_gb=10)) is None

    def test_disabled_when_threshold_zero(self) -> None:
        with patch.object(docker_module.shutil, "disk_usage") as usage:
            assert disk_guard_reason(_settings(min_free_gb=0)) is None
        usage.assert_not_called()

    def test_uninspectable_path_fails_open(self, caplog) -> None:
        settings = _settings(min_free_gb=10, disk_guard_path="/nonexistent/x/y")
        assert disk_guard_reason(settings) is None
        assert "guard skipped" in caplog.text

    def test_disk_free_gb_uses_path(self, tmp_path: Path) -> None:
        assert disk_free_gb(str(tmp_path)) > 0


# --- pipeline gates -------------------------------------------------------


class TestPipelineGates:
    async def test_disk_low_refuses_before_fetch(self, sessions, tmp_path) -> None:
        before = _sample("ephemeral_builds_total", result="refused")
        with _free(1):
            result, service, docker = await _create(
                _settings(min_free_gb=10), sessions, tmp_path
            )
        assert result["status"] == "refused"
        docker.fetch_pr_head.assert_not_awaited()
        service._get_token_for_repo.assert_not_awaited()
        row = (await _rows(sessions))[42]
        assert row.status == "failed"
        assert row.failure_reason == (
            "host disk low: 1.0 GB free (< 10 GB); preview not built"
        )
        service.notifier.failed.assert_awaited_once()
        assert service.notifier.failed.call_args.args[1] == row.failure_reason
        assert _sample("ephemeral_builds_total", result="refused") == before + 1

    async def test_cap_refuses_new_pr(self, sessions, tmp_path) -> None:
        await _seed(sessions, 1, "running")
        await _seed(sessions, 2, "building", repo="other/repo")
        await _seed(sessions, 3, "failed")  # does not occupy a slot
        result, service, docker = await _create(
            _settings(max_previews=2), sessions, tmp_path
        )
        assert result["status"] == "refused"
        docker.fetch_pr_head.assert_not_awaited()
        row = (await _rows(sessions))[42]
        assert row.status == "failed"
        assert row.failure_reason == (
            "preview limit reached (2 active); close another PR or raise "
            "EPHEMERAL_MAX_PREVIEWS"
        )
        service.notifier.failed.assert_awaited_once()

    async def test_under_cap_builds_and_sets_last_push_at(
        self, sessions, tmp_path
    ) -> None:
        await _seed(sessions, 1, "running")
        before = _sample("ephemeral_builds_total", result="ready")
        hist_before = _sample("ephemeral_build_seconds_count")
        start = datetime.now(timezone.utc)
        result, _service, docker = await _create(
            _settings(max_previews=2), sessions, tmp_path
        )
        assert result["status"] == "created"
        docker.fetch_pr_head.assert_awaited_once()
        row = (await _rows(sessions))[42]
        assert row.status == "running"
        pushed = row.last_push_at
        if pushed.tzinfo is None:
            pushed = pushed.replace(tzinfo=timezone.utc)
        assert pushed >= start.replace(microsecond=0)
        assert _sample("ephemeral_builds_total", result="ready") == before + 1
        assert _sample("ephemeral_build_seconds_count") == hist_before + 1

    async def test_rebuild_of_running_preview_ignores_cap(
        self, sessions, tmp_path
    ) -> None:
        await _seed(sessions, 1, "running")
        await _seed(sessions, 42, "running", served_sha=SHA1)
        result, _service, docker = await _create(
            _settings(max_previews=1), sessions, tmp_path, sha=SHA2
        )
        assert result["status"] == "created"
        assert (await _rows(sessions))[42].served_sha == SHA2

    async def test_failed_row_retry_counts_against_cap(
        self, sessions, tmp_path
    ) -> None:
        await _seed(sessions, 1, "running")
        await _seed(sessions, 42, "failed")
        result, _service, _docker = await _create(
            _settings(max_previews=1), sessions, tmp_path, sha=SHA2
        )
        assert result["status"] == "refused"

    async def test_cap_zero_disables(self, sessions, tmp_path) -> None:
        await _seed(sessions, 1, "running")
        result, _s, _d = await _create(_settings(max_previews=0), sessions, tmp_path)
        assert result["status"] == "created"

    async def test_disk_guard_applies_without_db(self, tmp_path) -> None:
        settings = _settings(min_free_gb=10)
        service = GitHubService(settings)
        service.notifier = AsyncMock()
        docker = MagicMock()
        docker._db = None
        wire_pipeline(service, docker, tmp_path)
        with _free(2):
            result = await service.create_preview(
                "owner", "repo", 7, "main", SHA1, docker_service=docker
            )
        assert result["status"] == "refused"
        docker.count_active_previews.assert_not_awaited()

    async def test_failed_and_superseded_metrics(self, sessions, tmp_path) -> None:
        from app.services.docker import SupersededError

        failed_before = _sample("ephemeral_builds_total", result="failed")
        sup_before = _sample("ephemeral_builds_total", result="superseded")
        service = GitHubService(_settings())
        service.notifier = AsyncMock()
        docker = MagicMock()
        docker._db = None
        wire_pipeline(service, docker, tmp_path)
        docker.compose_build = AsyncMock(side_effect=DockerServiceError("boom"))
        await service.create_preview("owner", "repo", 8, "main", SHA1, docker_service=docker)
        docker.fetch_pr_head = AsyncMock(side_effect=SupersededError(SHA1, SHA2))
        await service.create_preview("owner", "repo", 8, "main", SHA1, docker_service=docker)
        docker.fetch_pr_head = AsyncMock(side_effect=RuntimeError("unexpected"))
        with pytest.raises(RuntimeError):
            await service.create_preview(
                "owner", "repo", 8, "main", SHA1, docker_service=docker
            )
        assert _sample("ephemeral_builds_total", result="failed") == failed_before + 2
        assert _sample("ephemeral_builds_total", result="superseded") == sup_before + 1


class TestTeardownMetrics:
    async def test_teardown_counts_reason(self, tmp_path) -> None:
        service = GitHubService(_settings())
        service.notifier = AsyncMock()
        docker = MagicMock()
        docker._db = None
        wire_pipeline(service, docker, tmp_path)
        closed = _sample("ephemeral_teardowns_total", reason="closed")
        ttl = _sample("ephemeral_teardowns_total", reason="ttl")
        await service.teardown_preview("owner", "repo", 9, docker_service=docker)
        await service.teardown_preview(
            "owner", "repo", 9, docker_service=docker, reason="ttl"
        )
        assert _sample("ephemeral_teardowns_total", reason="closed") == closed + 1
        assert _sample("ephemeral_teardowns_total", reason="ttl") == ttl + 1


class TestCountActivePreviews:
    async def test_counts_building_and_running(self, sessions) -> None:
        await _seed(sessions, 1, "running")
        await _seed(sessions, 2, "building")
        await _seed(sessions, 3, "failed")
        async with sessions() as db:
            docker = DockerService(settings=_settings(), db_session=db)
            assert await docker.count_active_previews() == 2
            row = (await db.execute(
                select(PreviewEnvironment).where(PreviewEnvironment.pr_number == 1)
            )).scalar_one()
            assert await docker.count_active_previews(exclude_id=row.id) == 1


class TestDockerReconcilerHelpers:
    async def test_list_managed_containers(self) -> None:
        docker = DockerService(settings=_settings())
        client = MagicMock()
        client.containers.list.return_value = [
            SimpleNamespace(
                id="c1",
                status="running",
                labels={
                    "ephemeral.repo": "Owner/Repo",
                    "ephemeral.pr": "42",
                    "com.docker.compose.project": "ephemeral-pr-42-x",
                },
            ),
            SimpleNamespace(id="c2", status="exited", labels={"ephemeral.pr": "x"}),
            SimpleNamespace(id="c3", status="exited", labels=None),
        ]
        docker._client = client
        out = await docker.list_managed_containers()
        client.containers.list.assert_called_once_with(
            all=True, filters={"label": ["ephemeral.managed=true"]}
        )
        assert out[0] == {
            "id": "c1", "repo": "owner/repo", "pr": 42,
            "project": "ephemeral-pr-42-x", "status": "running",
        }
        assert out[1]["pr"] is None and out[2]["repo"] == ""

    async def test_list_managed_containers_raises_on_daemon_error(self) -> None:
        from docker.errors import DockerException

        docker = DockerService(settings=_settings())
        docker._client = MagicMock()
        docker._client.containers.list.side_effect = DockerException("down")
        with pytest.raises(DockerServiceError):
            await docker.list_managed_containers()

    async def test_prune_build_cache_command(self) -> None:
        docker = DockerService(settings=_settings())
        with patch.object(docker_module.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            await docker.prune_build_cache(10.0)
        cmd = run.call_args.args[0]
        assert cmd == ["docker", "builder", "prune", "-f", "--keep-storage", "10GB"]
        kwargs = run.call_args.kwargs
        assert kwargs["timeout"] == 300
        assert set(kwargs["env"]) >= {"PATH", "HOME", "DOCKER_HOST"}
        assert "GITHUB_WEBHOOK_SECRET" not in kwargs["env"]

    @pytest.mark.parametrize(
        "exc",
        [
            subprocess.TimeoutExpired(["docker"], 300),
            subprocess.CalledProcessError(1, ["docker"], b"", b"bad"),
            FileNotFoundError("docker"),
        ],
    )
    async def test_prune_build_cache_errors(self, exc) -> None:
        docker = DockerService(settings=_settings())
        with patch.object(docker_module.subprocess, "run", side_effect=exc):
            with pytest.raises(DockerServiceError):
                await docker.prune_build_cache(2.5)

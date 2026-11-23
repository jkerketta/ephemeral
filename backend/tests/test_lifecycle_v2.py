"""Preview lifecycle durability (fixes R5, R14, R16).

- The (repo, pr) row is created at the start of an attempt (``building``),
  reused across attempts, set ``running`` and COMMITTED before any GitHub
  notification, and ``failed`` is persisted on Docker errors.
- GitHub notifications are best-effort and never unwind provisioning.
- Teardown falls back to label-based cleanup when no row exists and works
  with ``docker_service=None`` (no NameError).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from docker.errors import DockerException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from pipeline_helpers import wire_pipeline

from app.config import Settings
from app.database import init_db
from app.models import PreviewEnvironment
from app.services.docker import DockerService, DockerServiceError
from app.services.github import (
    GitHubAPIError,
    GitHubService,
    _legacy_stack_project,
    _stack_project,
)

REPO = "owner/repo"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        github_app_id="12345",
        github_webhook_secret="test-secret-for-hmac",
    )


@pytest.fixture
def sessions(tmp_path: Path) -> async_sessionmaker[AsyncSession]:
    """Real SQLite DB initialized by init_db. NullPool: no connection is
    reused across the setup loop and the test's loop."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'life.db'}", poolclass=NullPool
    )
    asyncio.run(init_db(engine))
    return async_sessionmaker(engine, expire_on_commit=False)


async def _rows(sessions: async_sessionmaker[AsyncSession]) -> list[PreviewEnvironment]:
    """Read committed state through an independent session."""
    async with sessions() as other:
        result = await other.execute(select(PreviewEnvironment))
        return list(result.scalars().all())


def _wire(service: GitHubService, docker: DockerService, tmp_path: Path) -> None:
    wire_pipeline(service, docker, tmp_path)


class TestPersistBeforeNotify:
    @pytest.mark.asyncio
    async def test_notification_failure_keeps_committed_record(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        service = GitHubService(settings)
        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            _wire(service, docker, tmp_path)
            with (
                patch.object(
                    service,
                    "create_commit_status",
                    AsyncMock(side_effect=GitHubAPIError("forbidden", 403)),
                ),
                patch.object(
                    service,
                    "post_pr_comment",
                    AsyncMock(side_effect=RuntimeError("github unreachable")),
                ),
                caplog.at_level(logging.WARNING, logger="app.services"),
            ):
                result = await service.create_preview(
                    "owner", "repo", 42, "main", "sha1", docker_service=docker
                )
            # No commit by the caller: the record must already be durable.

        assert result["status"] == "created"
        docker.compose_down.assert_not_called()  # never unwound
        rows = await _rows(sessions)
        assert len(rows) == 1
        row = rows[0]
        assert (row.status, row.served_sha, row.stack) == ("running", "sha1", True)
        assert row.container_id is None and row.image_tag is None
        assert row.url.startswith("http://pr-42-owner-repo-")
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        assert all(r.exc_info for r in warnings)

    @pytest.mark.asyncio
    async def test_record_committed_before_ready_notification(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        service = GitHubService(settings)
        seen: dict[str, list[str]] = {"building": [], "ready": []}

        class Probe:
            async def building(self, ctx: object) -> None:
                seen["building"].extend(r.status for r in await _rows(sessions))

            async def ready(self, ctx: object, url: str, duration_s: float | None = None) -> None:
                seen["ready"].extend(r.status for r in await _rows(sessions))
                ctx.record.comment_id = 77  # type: ignore[attr-defined]

        service.notifier = Probe()  # type: ignore[assignment]
        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            _wire(service, docker, tmp_path)
            await service.create_preview(
                "owner", "repo", 42, "main", "sha1", docker_service=docker
            )
        assert seen == {"building": ["building"], "ready": ["running"]}
        # Whatever the notifier stored on the record is committed too.
        assert (await _rows(sessions))[0].comment_id == 77

    @pytest.mark.asyncio
    async def test_building_row_committed_before_provisioning(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        service = GitHubService(settings)
        seen: list[tuple[str, str]] = []

        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            _wire(service, docker, tmp_path)

            async def fetch_probe(*args: object, **kwargs: object) -> Path:
                seen.extend((r.status, r.branch) for r in await _rows(sessions))
                return tmp_path

            docker.fetch_pr_head = fetch_probe  # type: ignore[method-assign]
            await service.create_preview(
                "owner", "repo", 42, "feat", "sha1", docker_service=docker
            )
        assert seen == [("building", "feat")]


class TestFailedIsPersisted:
    @pytest.mark.asyncio
    async def test_docker_failure_persists_failed_and_retry_reuses_row(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        service = GitHubService(settings)
        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            _wire(service, docker, tmp_path)
            docker.compose_build = AsyncMock(  # type: ignore[method-assign]
                side_effect=DockerServiceError("build broke", output=b"step 3 failed\n")
            )
            with (
                patch.object(
                    service,
                    "create_commit_status",
                    AsyncMock(side_effect=GitHubAPIError("down", 502)),
                ),
                patch.object(
                    service,
                    "post_pr_comment",
                    AsyncMock(side_effect=GitHubAPIError("down", 502)),
                ),
            ):
                failed = await service.create_preview(
                    "owner", "repo", 42, "main", "sha1", docker_service=docker
                )
        assert failed["status"] == "failed"
        rows = await _rows(sessions)
        assert [(r.status, r.commit_sha) for r in rows] == [("failed", "sha1")]
        assert rows[0].failure_reason == "build broke"
        assert rows[0].log_tail == "step 3 failed"
        first_id = rows[0].id

        # Retry with a new commit: same row, now running, failure cleared.
        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            _wire(service, docker, tmp_path)
            ok = await service.create_preview(
                "owner", "repo", 42, "main", "sha2", docker_service=docker
            )
        assert ok["status"] == "created"
        rows = await _rows(sessions)
        assert [(r.id, r.status, r.commit_sha, r.served_sha) for r in rows] == [
            (first_id, "running", "sha2", "sha2")
        ]
        assert rows[0].failure_reason is None and rows[0].log_tail is None

    @pytest.mark.asyncio
    async def test_unexpected_error_cleans_half_stack_and_raises(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = GitHubService(settings)
        docker = MagicMock()
        docker._db = None
        wire_pipeline(service, docker, tmp_path)
        docker.compose_up_wait = AsyncMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError, match="boom"):
            await service.create_preview(
                "owner", "repo", 42, "main", "sha1", docker_service=docker
            )
        docker.compose_down.assert_called_once_with(_stack_project(REPO, 42))


class TestUniqueness:
    @pytest.mark.asyncio
    async def test_duplicate_repo_pr_rejected(
        self, sessions: async_sessionmaker[AsyncSession]
    ) -> None:
        async with sessions() as db:
            for _ in range(2):
                db.add(
                    PreviewEnvironment(
                        pr_number=1, repository=REPO, branch="b", commit_sha="s"
                    )
                )
            with pytest.raises(IntegrityError):
                await db.commit()

    @pytest.mark.asyncio
    async def test_upsert_and_list(
        self, settings: Settings, sessions: async_sessionmaker[AsyncSession]
    ) -> None:
        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            first = await docker.upsert_preview_record(
                1, REPO, branch="b", commit_sha="s1", status="building"
            )
            second = await docker.upsert_preview_record(
                1, REPO, branch="b", commit_sha="s2", status="running",
                container_id="c", image_tag="i", preview_url="u", stack=True,
            )
            assert first.id == second.id
            await docker.upsert_preview_record(
                2, "other/repo", branch="b", commit_sha="s", status="building"
            )
            await db.commit()
            records = await docker.list_preview_records()
        assert sorted((r.repository, r.pr_number) for r in records) == [
            ("other/repo", 2),
            (REPO, 1),
        ]
        row = next(r for r in await _rows(sessions) if r.pr_number == 1)
        assert (row.status, row.commit_sha, row.stack) == ("running", "s2", True)


def _teardown_docker(record: object) -> MagicMock:
    docker = MagicMock()
    docker._db = MagicMock()
    docker.get_preview_by_pr = AsyncMock(return_value=record)
    docker.delete_preview_record = AsyncMock()
    docker.stop_container = AsyncMock()
    docker.compose_down = MagicMock()
    docker.remove_labeled_previews = AsyncMock(return_value=1)
    return docker


class TestTeardownFallback:
    @pytest.mark.asyncio
    async def test_no_record_sweeps_labels_and_both_projects(
        self, settings: Settings
    ) -> None:
        docker = _teardown_docker(None)
        result = await GitHubService(settings).teardown_preview(
            "owner", "repo", 42, docker_service=docker
        )
        assert result["status"] == "torn_down"
        docker.remove_labeled_previews.assert_awaited_once_with(REPO, 42)
        assert [c.args for c in docker.compose_down.call_args_list] == [
            (_stack_project(REPO, 42),),
            (_legacy_stack_project(REPO, 42),),
        ]
        docker.delete_preview_record.assert_awaited_once_with(42, REPO)

    @pytest.mark.asyncio
    async def test_fallback_failures_are_best_effort(
        self, settings: Settings
    ) -> None:
        docker = _teardown_docker(None)
        docker.compose_down = MagicMock(side_effect=DockerServiceError("x"))
        docker.remove_labeled_previews = AsyncMock(
            side_effect=DockerServiceError("daemon down")
        )
        result = await GitHubService(settings).teardown_preview(
            "owner", "repo", 42, docker_service=docker
        )
        assert result["status"] == "torn_down"

    @pytest.mark.asyncio
    async def test_uppercase_legacy_project_is_skipped(
        self, settings: Settings
    ) -> None:
        docker = _teardown_docker(None)
        await GitHubService(settings).teardown_preview(
            "Owner", "Repo", 42, docker_service=docker
        )
        assert [c.args for c in docker.compose_down.call_args_list] == [
            (_stack_project("Owner/Repo", 42),),
        ]

    @pytest.mark.asyncio
    async def test_building_row_without_container_uses_fallback(
        self, settings: Settings
    ) -> None:
        record = SimpleNamespace(stack=False, container_id=None)
        docker = _teardown_docker(record)
        result = await GitHubService(settings).teardown_preview(
            "owner", "repo", 42, docker_service=docker
        )
        assert result["status"] == "torn_down"
        docker.remove_labeled_previews.assert_awaited_once_with(REPO, 42)
        docker.stop_container.assert_not_called()

    @pytest.mark.asyncio
    async def test_stack_compose_down_failure_keeps_record(
        self, settings: Settings
    ) -> None:
        record = SimpleNamespace(stack=True, container_id=None)
        docker = _teardown_docker(record)
        docker.compose_down = MagicMock(side_effect=DockerServiceError("x"))
        result = await GitHubService(settings).teardown_preview(
            "owner", "repo", 42, docker_service=docker
        )
        assert result["status"] == "failed"
        docker.delete_preview_record.assert_not_called()
        docker.remove_labeled_previews.assert_not_called()

    @pytest.mark.asyncio
    async def test_docker_service_none_has_no_name_error(
        self, settings: Settings
    ) -> None:
        """R16: DockerService must be importable inside teardown_preview."""
        made = _teardown_docker(None)
        made._db = None
        with patch(
            "app.services.docker.DockerService", return_value=made
        ) as factory:
            result = await GitHubService(settings).teardown_preview(
                "owner", "repo", 42
            )
        factory.assert_called_once_with(db_session=None)
        assert result["status"] == "torn_down"
        made.remove_labeled_previews.assert_awaited_once_with(REPO, 42)


def _container(cid: str, labels: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(id=cid, labels=labels)


class TestLabeledCleanup:
    @pytest.mark.asyncio
    async def test_remove_labeled_previews_filters_and_counts(
        self, settings: Settings
    ) -> None:
        owned = {
            "ephemeral.managed": "true",
            "ephemeral.repo": "owner/repo",
            "ephemeral.pr": "42",
        }
        ok, stuck, foreign = MagicMock(), MagicMock(), MagicMock()
        ok.id, ok.labels = "aaa", dict(owned)
        stuck.id, stuck.labels = "bbb", dict(owned)
        stuck.stop.side_effect = DockerException("stuck")
        # Daemon filter is the first line; local re-check is the second.
        foreign.id, foreign.labels = "ccc", {**owned, "ephemeral.pr": "43"}
        client = MagicMock()
        client.containers.list.return_value = [ok, stuck, foreign]
        service = DockerService(settings=settings)
        service._client = client

        removed = await service.remove_labeled_previews("Owner/Repo", 42)

        assert removed == 1
        ok.remove.assert_called_once_with(force=True, v=True)
        foreign.stop.assert_not_called()
        foreign.remove.assert_not_called()
        client.containers.list.assert_called_once_with(
            all=True,
            filters={
                "label": [
                    "ephemeral.managed=true",
                    "ephemeral.repo=owner/repo",
                    "ephemeral.pr=42",
                ]
            },
        )

    @pytest.mark.asyncio
    async def test_sweep_skips_vanished_container(self, settings: Settings) -> None:
        from docker.errors import NotFound

        gone = MagicMock()
        gone.id = "ddd"
        gone.labels = {
            "ephemeral.managed": "true",
            "ephemeral.repo": "owner/repo",
            "ephemeral.pr": "1",
        }
        gone.stop.side_effect = NotFound("gone")
        client = MagicMock()
        client.containers.list.return_value = [gone]
        service = DockerService(settings=settings)
        service._client = client
        assert await service.remove_labeled_previews(REPO, 1) == 0

    @pytest.mark.asyncio
    async def test_remove_labeled_previews_none_found(
        self, settings: Settings
    ) -> None:
        client = MagicMock()
        client.containers.list.return_value = []
        service = DockerService(settings=settings)
        service._client = client
        assert await service.remove_labeled_previews(REPO, 1) == 0

    @pytest.mark.asyncio
    async def test_labeled_pr_numbers(self, settings: Settings) -> None:
        client = MagicMock()
        client.containers.list.return_value = [
            _container("a", {"ephemeral.pr": "3"}),
            _container("b", {"ephemeral.pr": "7"}),
            _container("c", {"ephemeral.pr": "junk"}),
            _container("d", None),  # type: ignore[arg-type]
        ]
        service = DockerService(settings=settings)
        service._client = client
        assert await service.labeled_pr_numbers(REPO) == {3, 7}

    @pytest.mark.asyncio
    async def test_list_failure_raises_service_error(
        self, settings: Settings
    ) -> None:
        client = MagicMock()
        client.containers.list.side_effect = DockerException("no daemon")
        service = DockerService(settings=settings)
        service._client = client
        with pytest.raises(DockerServiceError):
            await service.remove_labeled_previews(REPO, 1)

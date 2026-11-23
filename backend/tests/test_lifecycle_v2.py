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


def _wire_single_image(docker: DockerService, tmp_path: Path) -> None:
    docker.clone_repo = AsyncMock(return_value=tmp_path)  # type: ignore[method-assign]
    docker.get_compose_file = MagicMock(return_value=None)  # type: ignore[method-assign]
    docker.build_image = AsyncMock(return_value="ephemeral-preview:sha1")  # type: ignore[method-assign]
    docker._ensure_network = AsyncMock()  # type: ignore[method-assign]
    docker.start_container = AsyncMock(return_value="cid-0123456789ab")  # type: ignore[method-assign]
    docker.stop_container = AsyncMock()  # type: ignore[method-assign]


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
            _wire_single_image(docker, tmp_path)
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
                caplog.at_level(logging.WARNING, logger="app.services.github"),
            ):
                result = await service.create_preview(
                    "owner", "repo", 42, "main", "sha1", docker_service=docker
                )
            # No commit by the caller: the record must already be durable.

        assert result["status"] == "created"
        docker.stop_container.assert_not_called()  # never unwound
        rows = await _rows(sessions)
        assert len(rows) == 1
        assert rows[0].status == "running"
        assert rows[0].container_id == "cid-0123456789ab"
        assert rows[0].image_tag == "ephemeral-preview:sha1"
        assert rows[0].url.startswith("https://pr-42-owner-repo-")
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        assert all(r.exc_info for r in warnings)

    @pytest.mark.asyncio
    async def test_record_committed_before_first_notification(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        service = GitHubService(settings)
        seen: list[str] = []

        async def status_probe(*args: object, **kwargs: object) -> None:
            seen.extend(r.status for r in await _rows(sessions))

        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            _wire_single_image(docker, tmp_path)
            with (
                patch.object(service, "create_commit_status", status_probe),
                patch.object(service, "post_pr_comment", AsyncMock()),
            ):
                await service.create_preview(
                    "owner", "repo", 42, "main", "sha1", docker_service=docker
                )
        assert seen == ["running"]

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
            _wire_single_image(docker, tmp_path)

            async def clone_probe(*args: object) -> Path:
                seen.extend((r.status, r.branch) for r in await _rows(sessions))
                return tmp_path

            docker.clone_repo = clone_probe  # type: ignore[method-assign]
            with (
                patch.object(service, "create_commit_status", AsyncMock()),
                patch.object(service, "post_pr_comment", AsyncMock()),
            ):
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
            _wire_single_image(docker, tmp_path)
            docker.build_image = AsyncMock(  # type: ignore[method-assign]
                side_effect=DockerServiceError("build broke")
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
        first_id = rows[0].id

        # Retry with a new commit: same row, now running.
        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            _wire_single_image(docker, tmp_path)
            with (
                patch.object(service, "create_commit_status", AsyncMock()),
                patch.object(service, "post_pr_comment", AsyncMock()),
            ):
                ok = await service.create_preview(
                    "owner", "repo", 42, "main", "sha2", docker_service=docker
                )
        assert ok["status"] == "created"
        rows = await _rows(sessions)
        assert [(r.id, r.status, r.commit_sha) for r in rows] == [
            (first_id, "running", "sha2")
        ]

    @pytest.mark.asyncio
    async def test_unexpected_persist_error_removes_single_container(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = GitHubService(settings)
        docker = MagicMock()
        docker._db = MagicMock()
        docker._db.commit = AsyncMock()
        docker.get_preview_by_pr = AsyncMock(return_value=None)
        docker.upsert_preview_record = AsyncMock(
            side_effect=[None, RuntimeError("db gone")]
        )
        docker.clone_repo = AsyncMock(return_value=tmp_path)
        docker.get_compose_file = MagicMock(return_value=None)
        docker.build_image = AsyncMock(return_value="img")
        docker._ensure_network = AsyncMock()
        docker.start_container = AsyncMock(return_value="cid-0123456789ab")
        docker.stop_container = AsyncMock(side_effect=DockerServiceError("x"))

        with pytest.raises(RuntimeError, match="db gone"):
            await service.create_preview(
                "owner", "repo", 42, "main", "sha1", docker_service=docker
            )
        docker.stop_container.assert_awaited_once_with("cid-0123456789ab")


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
        client = MagicMock()
        client.containers.list.return_value = [
            _container("aaa", {}),
            _container("bbb", {}),
        ]
        service = DockerService(settings=settings)
        service._client = client

        def stop(cid: str) -> None:
            if cid == "bbb":
                raise DockerServiceError("stuck")

        with patch.object(service, "_stop_container_sync", side_effect=stop):
            removed = await service.remove_labeled_previews("Owner/Repo", 42)

        assert removed == 1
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

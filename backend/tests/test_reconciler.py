"""C2: reconciler pass (orphans, TTL, missing containers, stuck builds,
GC, gauge) and its start/stop loop. Docker is mocked; the DB is real
SQLite (one file per test)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.database import init_db
from app.models import Delivery, Job, PreviewEnvironment
from app.services import docker as docker_module
from app.services import reconciler
from app.services.docker import DockerServiceError

SHA1, SHA2 = "1" * 40, "2" * 40
GB = 1024**3


def _settings(**kw: Any) -> Settings:
    return Settings(github_app_id="1", github_webhook_secret="s").model_copy(
        update=kw
    )


def _ago(**delta: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


@pytest.fixture
def sessions(tmp_path: Path) -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'rec.db'}", poolclass=NullPool
    )
    asyncio.run(init_db(engine))
    return async_sessionmaker(engine, expire_on_commit=False)


def _container(repo: str, pr: int | None, status: str = "running") -> dict[str, Any]:
    return {"id": f"c-{repo}-{pr}", "repo": repo, "pr": pr, "project": "p", "status": status}


def _docker(containers: list[dict[str, Any]] | Exception | None = None) -> MagicMock:
    docker = MagicMock()
    if isinstance(containers, Exception):
        docker.list_managed_containers = AsyncMock(side_effect=containers)
    else:
        docker.list_managed_containers = AsyncMock(return_value=containers or [])
    docker.sweep_stale_images = AsyncMock(return_value=[])
    docker.prune_build_cache = AsyncMock()
    docker.ensure_traefik_edges = AsyncMock(return_value=0)
    docker.gc_builders = AsyncMock(return_value=[])
    return docker


def _github() -> MagicMock:
    gh = MagicMock()
    gh.post_pr_comment = AsyncMock(return_value={})
    gh.notifier = MagicMock()
    gh.notifier.failed = AsyncMock()
    return gh


async def _add(sessions, *objs: Any) -> None:
    async with sessions() as db:
        db.add_all(objs)
        await db.commit()


def _row(pr: int, status: str = "running", repo: str = "Owner/Repo", **kw: Any) -> PreviewEnvironment:
    kw.setdefault("last_push_at", _ago(minutes=5))
    kw.setdefault("stack", True)
    return PreviewEnvironment(
        pr_number=pr, repository=repo, branch="feat", commit_sha=SHA2,
        status=status, **kw,
    )


async def _jobs(sessions) -> list[Job]:
    async with sessions() as db:
        return list((await db.execute(select(Job).order_by(Job.id))).scalars().all())


async def _run(sessions, docker=None, github=None, **settings: Any) -> dict[str, int]:
    settings.setdefault("min_free_gb", 0)
    return await reconciler.run_once(
        _settings(**settings),
        session_factory=sessions,
        docker_service=docker or _docker(),
        github_service=github or _github(),
    )


def _actions(action: str) -> float:
    return REGISTRY.get_sample_value(
        "ephemeral_reconcile_actions_total", {"action": action}
    ) or 0.0


class TestOrphans:
    async def test_orphan_without_row_or_job_gets_destroy(self, sessions) -> None:
        await _add(sessions, _row(1))
        before = _actions("orphan_destroy")
        docker = _docker([
            _container("owner/repo", 1),  # has a row (case-insensitive)
            _container("other/repo", 5, "exited"),
            _container("other/repo", 5),  # same PR, one job only
            _container("busy/repo", 6),
            _container("", 7),  # unattributable
            _container("x/y", None),
        ])
        await _add(sessions, Job(repository="Busy/Repo", pr_number=6, kind="upsert", status="running"))
        counts = await _run(sessions, docker)
        assert counts["orphan_destroy"] == 1
        jobs = [j for j in await _jobs(sessions) if j.status == "pending"]
        assert [(j.repository, j.pr_number, j.kind) for j in jobs] == [
            ("other/repo", 5, "destroy")
        ]
        assert _actions("orphan_destroy") == before + 1

    async def test_daemon_down_skips_container_steps(self, sessions, caplog) -> None:
        await _add(sessions, _row(1))
        counts = await _run(sessions, _docker(DockerServiceError("down")))
        assert counts["orphan_destroy"] == counts["rebuild"] == 0
        assert counts["errors"] >= 1
        assert await _jobs(sessions) == []
        assert "skipping orphan/missing-container" in caplog.text


class TestMissingContainers:
    async def test_running_row_without_containers_rebuilds(self, sessions) -> None:
        await _add(
            sessions,
            _row(1, served_sha=SHA1),  # gone → rebuild at served sha
            _row(2),  # no served_sha → commit_sha
            _row(3),  # alive
            _row(4, stack=False),  # legacy pre-V2 single-container row: ignored
            _row(5),  # has a pending job
            _row(6, status="failed"),
        )
        await _add(sessions, Job(repository="Owner/Repo", pr_number=5, kind="upsert", status="pending"))
        docker = _docker([
            _container("owner/repo", 3),
            _container("owner/repo", 1, "exited"),
        ])
        before = _actions("rebuild")
        counts = await _run(sessions, docker)
        assert counts["rebuild"] == 2
        jobs = {j.pr_number: j for j in await _jobs(sessions) if j.kind == "upsert" and j.pr_number != 5}
        assert (jobs[1].branch, jobs[1].sha, jobs[1].repository) == ("feat", SHA1, "Owner/Repo")
        assert jobs[2].sha == SHA2
        assert _actions("rebuild") == before + 2


class TestStuckBuilds:
    async def test_old_building_row_without_running_job_fails(self, sessions) -> None:
        await _add(
            sessions,
            _row(1, status="building", updated_at=_ago(hours=2)),
            _row(2, status="building", updated_at=_ago(hours=2)),  # job running
            _row(3, status="building"),  # recent
            _row(4, status="building", updated_at=_ago(hours=3), served_sha=SHA1, url="http://u"),
        )
        await _add(sessions, Job(repository="owner/repo", pr_number=2, kind="upsert", status="running"))
        gh = _github()
        counts = await _run(sessions, _docker([_container("owner/repo", n) for n in (1, 2, 3, 4)]), gh)
        assert counts["stuck_failed"] == 2
        async with sessions() as db:
            rows = {r.pr_number: r for r in (await db.execute(select(PreviewEnvironment))).scalars()}
        assert (rows[1].status, rows[1].failure_reason) == ("failed", reconciler.STUCK_REASON)
        assert rows[2].status == rows[3].status == "building"
        assert gh.notifier.failed.await_count == 2
        calls = {c.args[0].pr_number: c for c in gh.notifier.failed.await_args_list}
        ctx = calls[1].args[0]
        assert (ctx.owner, ctx.repo, ctx.sha) == ("Owner", "Repo", SHA2)
        assert calls[4].kwargs == {"last_good_url": "http://u", "last_good_sha": SHA1}

    async def test_notifier_failure_is_swallowed(self, sessions) -> None:
        await _add(sessions, _row(1, status="building", updated_at=_ago(hours=2)))
        gh = _github()
        gh.notifier.failed = AsyncMock(side_effect=RuntimeError("github down"))
        counts = await _run(sessions, _docker([_container("owner/repo", 1)]), gh)
        assert counts["stuck_failed"] == 1 and counts["errors"] == 0


class TestTTL:
    async def test_idle_preview_destroyed_with_comment(self, sessions) -> None:
        await _add(
            sessions,
            _row(1, last_push_at=_ago(hours=50)),
            _row(2, last_push_at=None, updated_at=_ago(hours=50)),  # fallback
            _row(3),  # fresh
            _row(4, last_push_at=_ago(hours=50)),  # destroy already pending
        )
        await _add(sessions, Job(repository="Owner/Repo", pr_number=4, kind="destroy", status="pending"))
        gh = _github()
        containers = [_container("owner/repo", n) for n in (1, 2, 3, 4)]
        before = _actions("ttl_destroy")
        counts = await _run(sessions, _docker(containers), gh, preview_ttl_hours=48)
        assert counts["ttl_destroy"] == 2
        assert counts["rebuild"] == 0  # TTL'd rows have a pending job now
        destroys = sorted(
            j.pr_number for j in await _jobs(sessions)
            if j.kind == "destroy" and j.status == "pending"
        )
        assert destroys == [1, 2, 4]
        assert gh.post_pr_comment.await_count == 2
        args = gh.post_pr_comment.await_args_list[0].args
        assert args[:2] == ("Owner", "Repo")
        assert args[3] == (
            "Preview expired after 48 h without pushes; push a commit to recreate it."
        )
        assert _actions("ttl_destroy") == before + 2

    async def test_comment_failure_is_best_effort(self, sessions) -> None:
        await _add(sessions, _row(1, last_push_at=_ago(hours=50)))
        gh = _github()
        gh.post_pr_comment = AsyncMock(side_effect=RuntimeError("nope"))
        counts = await _run(sessions, _docker([_container("owner/repo", 1)]), gh, preview_ttl_hours=1)
        assert counts["ttl_destroy"] == 1 and counts["errors"] == 0

    async def test_ttl_zero_disables(self, sessions) -> None:
        await _add(sessions, _row(1, last_push_at=_ago(days=400)))
        counts = await _run(sessions, _docker([_container("owner/repo", 1)]), preview_ttl_hours=0)
        assert counts["ttl_destroy"] == 0


class TestGarbageCollection:
    async def test_gc_prunes_images_cache_and_rows(self, sessions) -> None:
        await _add(
            sessions,
            Delivery(delivery_id="old", received_at=_ago(hours=25)),
            Delivery(delivery_id="new", received_at=_ago(hours=1)),
            Job(repository="o/r", pr_number=1, kind="upsert", status="done", updated_at=_ago(days=8)),
            Job(repository="o/r", pr_number=1, kind="upsert", status="dead", updated_at=_ago(days=8)),
            Job(repository="o/r", pr_number=1, kind="upsert", status="superseded", updated_at=_ago(days=1)),
            Job(repository="o/r", pr_number=2, kind="upsert", status="pending", updated_at=_ago(days=30)),
        )
        docker = _docker()
        docker.sweep_stale_images = AsyncMock(return_value=["ephemeral-pr-1-x-web:latest"])
        counts = await _run(sessions, docker, image_retention_days=5, build_cache_keep_gb=7.5)
        docker.sweep_stale_images.assert_awaited_once_with(max_age_days=5)
        docker.prune_build_cache.assert_awaited_once_with(7.5)
        assert counts["images_swept"] == 1
        assert counts["deliveries_pruned"] == 1
        assert counts["jobs_pruned"] == 2
        async with sessions() as db:
            assert [d.delivery_id for d in (await db.execute(select(Delivery))).scalars()] == ["new"]
        assert sorted(j.status for j in await _jobs(sessions)) == ["pending", "superseded"]

    async def test_gc_failures_are_isolated(self, sessions) -> None:
        docker = _docker()
        docker.sweep_stale_images = AsyncMock(side_effect=RuntimeError("x"))
        docker.prune_build_cache = AsyncMock(side_effect=DockerServiceError("y"))
        await _add(sessions, _row(1))
        counts = await _run(sessions, docker)
        assert counts["errors"] == 2
        assert counts["active"] == 1


class TestBuilderGc:
    """H3: idle per-repo builders are removed by the GC pass."""

    async def test_live_repos_come_from_containers_rows_and_jobs(self, sessions) -> None:
        await _add(
            sessions,
            _row(2, "running", repo="B/Rows"),
            _row(3, "failed", repo="c/failed"),
            Job(repository="D/Job", pr_number=4, kind="upsert", status="pending"),
            Job(repository="e/done", pr_number=5, kind="upsert", status="done"),
        )
        docker = _docker([_container("a/live", 1)])
        docker.gc_builders = AsyncMock(return_value=["ephemeral-b-x"])
        counts = await _run(sessions, docker, build_cache_keep_gb=3.0)
        live, keep = docker.gc_builders.await_args.args
        assert live == {"a/live", "b/rows", "d/job"}
        assert keep == 3.0
        assert counts["builders_removed"] == 1

    async def test_skipped_when_the_daemon_cannot_be_listed(self, sessions) -> None:
        docker = _docker(DockerServiceError("down"))
        await _run(sessions, docker)
        docker.gc_builders.assert_not_awaited()


class TestGaugeDiskAndIsolation:
    async def test_active_gauge(self, sessions) -> None:
        await _add(sessions, _row(1), _row(2, status="building"), _row(3, status="failed"))
        counts = await _run(sessions, _docker([_container("owner/repo", n) for n in (1, 2)]))
        assert counts["active"] == 2
        assert REGISTRY.get_sample_value("ephemeral_active_previews") == 2

    async def test_disk_low_logs_warning(self, sessions, caplog) -> None:
        usage = SimpleNamespace(total=100 * GB, used=0, free=2 * GB)
        with patch.object(docker_module.shutil, "disk_usage", return_value=usage):
            await _run(sessions, min_free_gb=10)
        assert "host disk low: 2.0 GB free (< 10 GB)" in caplog.text

    async def test_failing_step_does_not_stop_others(self, sessions, caplog) -> None:
        await _add(sessions, _row(1, last_push_at=_ago(hours=50)))
        real_enqueue = reconciler.jobs.enqueue
        calls: list[str] = []

        async def flaky(session, **kw):
            calls.append(kw["kind"])
            if kw["kind"] == "destroy":
                raise RuntimeError("db hiccup")
            return await real_enqueue(session, **kw)

        with patch.object(reconciler.jobs, "enqueue", side_effect=flaky):
            counts = await _run(sessions, _docker([]), preview_ttl_hours=1)
        assert counts["errors"] == 1
        # TTL failed and rolled back → missing-container step still ran.
        assert counts["rebuild"] == 1
        assert "Reconciler step ttl failed" in caplog.text

    async def test_default_collaborators(self, sessions, monkeypatch) -> None:
        """No injected services: DockerService/GitHubService/session
        factory come from the app defaults."""
        from app import database

        monkeypatch.setattr(database, "async_session", sessions)
        docker = _docker()
        monkeypatch.setattr(reconciler, "DockerService", lambda settings: docker)
        await _add(sessions, _row(1, status="building", updated_at=_ago(hours=2)))
        with patch("app.services.github.GitHubService") as gh_cls:
            gh_cls.return_value = _github()
            counts = await reconciler.run_once(_settings(min_free_gb=0))
        assert counts["stuck_failed"] == 1
        gh_cls.return_value.notifier.failed.assert_awaited_once()
        docker.list_managed_containers.assert_awaited_once()


class TestLoop:
    async def test_start_runs_pass_then_stop_cancels(self, monkeypatch) -> None:
        passes: list[int] = []
        ran = asyncio.Event()

        async def fake_run_once() -> dict[str, int]:
            passes.append(1)
            ran.set()
            return {}

        monkeypatch.setenv("EPHEMERAL_RECONCILE_INTERVAL", "3600")
        monkeypatch.setattr(reconciler, "run_once", fake_run_once)
        await reconciler.start()
        await reconciler.start()  # idempotent while running
        await asyncio.wait_for(ran.wait(), 1)
        task = reconciler._task
        assert task is not None and not task.done()
        await reconciler.stop(timeout=1)
        assert task.done() and reconciler._task is None
        assert passes == [1]
        await reconciler.stop()  # no-op when stopped

    async def test_interval_zero_runs_startup_pass_only(self, monkeypatch) -> None:
        calls: list[int] = []

        async def boom() -> dict[str, int]:
            calls.append(1)
            raise RuntimeError("pass crashed")

        monkeypatch.setenv("EPHEMERAL_RECONCILE_INTERVAL", "0")
        monkeypatch.setattr(reconciler, "run_once", boom)
        await reconciler.start()
        task = reconciler._task
        await asyncio.wait_for(task, 1)  # crash is logged, loop exits
        assert calls == [1]
        await reconciler.stop()

    async def test_periodic_loop_repeats(self, monkeypatch) -> None:
        calls: list[int] = []
        twice = asyncio.Event()

        async def count() -> dict[str, int]:
            calls.append(1)
            if len(calls) >= 2:
                twice.set()
            return {}

        monkeypatch.setenv("EPHEMERAL_RECONCILE_INTERVAL", "0.01")
        monkeypatch.setattr(reconciler, "run_once", count)
        await reconciler.start()
        await asyncio.wait_for(twice.wait(), 2)
        await reconciler.stop(timeout=1)
        assert len(calls) >= 2

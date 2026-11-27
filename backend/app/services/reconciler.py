"""Background reconciler loop (plan Phase C, task C2).

Lifespan contract (app.main): ``await start()`` after init_db returns
immediately (the first pass runs in a task); ``await stop()`` on shutdown
cancels the loop within the drain timeout.

One pass (:func:`run_once`) compares Docker's labeled containers with the
``preview_environments`` rows and the job queue, and only ever *enqueues*
work: the worker owns the preview lifecycle. Steps are isolated — one
failing step is logged and the rest still run.

1. orphan containers (labels, no row, no active job) → ``destroy`` job;
2. TTL: rows idle longer than ``preview_ttl_hours`` → ``destroy`` job and a
   best-effort PR comment;
3. ``running`` rows whose containers are gone → ``upsert`` job (rebuild);
   then Traefik is re-attached to every live preview's edge network (the
   one direct Docker action: recreating Traefik drops those connections);
4. rows stuck in ``building`` > 1 h with no running job → ``failed``;
5. GC: stale images, build cache, idle per-repo builders, old deliveries
   and finished jobs;
6. disk guard warning and the ``ephemeral_active_previews`` gauge.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select

from app import metrics
from app.config import Settings, get_settings
from app.models import Delivery, Job, PreviewEnvironment
from app.services import jobs
from app.services.docker import (
    ACTIVE_STATUSES,
    DockerService,
    disk_guard_reason,
)
from app.services.notify import NotifyContext

logger = logging.getLogger(__name__)

STUCK_BUILD_AFTER = timedelta(hours=1)
DELIVERY_RETENTION = timedelta(hours=24)
FINISHED_JOB_RETENTION = timedelta(days=7)
FINISHED_JOB_STATUSES = (jobs.DONE, jobs.SUPERSEDED, jobs.DEAD)
STUCK_REASON = "build interrupted (backend restart)"

Key = tuple[str, int]

_task: asyncio.Task[None] | None = None


def _key(repository: str, pr_number: int) -> Key:
    return (repository.strip().lower(), int(pr_number))


def _aware(value: datetime | None) -> datetime | None:
    """SQLite hands back naive UTC timestamps; Postgres aware ones."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _split(repository: str) -> tuple[str, str]:
    owner, _, repo = repository.partition("/")
    return owner, repo


def _default_session_factory() -> Callable[[], Any]:
    from app import database

    return database.async_session


def _default_github(settings: Settings) -> Any:
    from app.services.github import GitHubService

    return GitHubService(settings)


async def _active_job_keys(session: Any, *statuses: str) -> set[Key]:
    rows = (
        await session.execute(
            select(Job.repository, Job.pr_number).where(Job.status.in_(statuses))
        )
    ).all()
    return {_key(repo, pr) for repo, pr in rows}


async def run_once(
    settings: Settings | None = None,
    *,
    session_factory: Callable[[], Any] | None = None,
    docker_service: Any | None = None,
    github_service: Any | None = None,
) -> dict[str, int]:
    """Run one reconciliation pass; return per-action counts."""
    settings = settings or get_settings()
    factory = session_factory or _default_session_factory()
    docker = docker_service or DockerService(settings=settings)
    counts: dict[str, int] = {
        "orphan_destroy": 0,
        "ttl_destroy": 0,
        "rebuild": 0,
        "traefik_attached": 0,
        "stuck_failed": 0,
        "images_swept": 0,
        "builders_removed": 0,
        "deliveries_pruned": 0,
        "jobs_pruned": 0,
        "errors": 0,
    }
    github: Any | None = github_service

    def gh() -> Any:
        nonlocal github
        if github is None:
            github = _default_github(settings)
        return github

    containers: list[dict[str, Any]] | None
    try:
        containers = await docker.list_managed_containers()
    except Exception:  # noqa: BLE001 - daemon down: skip container steps
        logger.warning(
            "Reconciler: cannot list managed containers; skipping "
            "orphan/missing-container checks this pass",
            exc_info=True,
        )
        containers = None
        counts["errors"] += 1

    async def step(name: str, fn: Callable[[Any], Any]) -> None:
        try:
            async with factory() as session:
                await fn(session)
                await session.commit()
        except Exception:  # noqa: BLE001 - steps are isolated
            counts["errors"] += 1
            logger.exception("Reconciler step %s failed", name)

    # 1. Orphan containers -------------------------------------------------
    async def orphans(session: Any) -> None:
        assert containers is not None
        rows = (
            await session.execute(
                select(PreviewEnvironment.repository, PreviewEnvironment.pr_number)
            )
        ).all()
        known = {_key(repo, pr) for repo, pr in rows}
        busy = await _active_job_keys(session, jobs.PENDING, jobs.RUNNING)
        seen: set[Key] = set()
        for c in containers:
            if not c.get("repo") or c.get("pr") is None:
                continue
            key = (c["repo"], c["pr"])
            if key in seen or key in known or key in busy:
                continue
            seen.add(key)
            await jobs.enqueue(
                session,
                repository=key[0],
                pr_number=key[1],
                kind="destroy",
                reason="orphan",
            )
            counts["orphan_destroy"] += 1
            metrics.RECONCILE_ACTIONS.labels("orphan_destroy").inc()
            logger.warning(
                "Reconciler: orphan preview containers for %s#%d (no row); "
                "destroy enqueued",
                key[0],
                key[1],
            )

    if containers is not None:
        await step("orphans", orphans)

    # 2. TTL -------------------------------------------------------------------
    ttl_comments: list[tuple[str, int]] = []

    async def ttl(session: Any) -> None:
        hours = settings.preview_ttl_hours
        if hours <= 0:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        busy = await _active_job_keys(session, jobs.PENDING, jobs.RUNNING)
        rows = (await session.execute(select(PreviewEnvironment))).scalars().all()
        for row in rows:
            last = _aware(row.last_push_at) or _aware(row.updated_at)
            if last is None or last >= cutoff:
                continue
            if _key(row.repository, row.pr_number) in busy:
                continue
            await jobs.enqueue(
                session,
                repository=row.repository,
                pr_number=row.pr_number,
                kind="destroy",
                reason="ttl",
            )
            counts["ttl_destroy"] += 1
            metrics.RECONCILE_ACTIONS.labels("ttl_destroy").inc()
            ttl_comments.append((row.repository, row.pr_number))
            logger.info(
                "Reconciler: preview %s#%d idle > %d h; destroy enqueued",
                row.repository,
                row.pr_number,
                hours,
            )

    await step("ttl", ttl)
    for repository, pr_number in ttl_comments:
        owner, repo = _split(repository)
        try:
            await gh().post_pr_comment(
                owner,
                repo,
                pr_number,
                f"Preview expired after {settings.preview_ttl_hours} h without "
                "pushes; push a commit to recreate it.",
            )
        except Exception:  # noqa: BLE001 - feedback is best-effort
            logger.warning(
                "Reconciler: TTL comment failed for %s#%d",
                repository,
                pr_number,
                exc_info=True,
            )

    # 3. Running rows whose containers are gone ------------------------------
    async def missing(session: Any) -> None:
        assert containers is not None
        alive = {
            (c["repo"], c["pr"])
            for c in containers
            if c.get("status") == "running" and c.get("pr") is not None
        }
        busy = await _active_job_keys(session, jobs.PENDING, jobs.RUNNING)
        rows = (
            await session.execute(
                select(PreviewEnvironment).where(PreviewEnvironment.status == "running")
            )
        ).scalars().all()
        for row in rows:
            key = _key(row.repository, row.pr_number)
            if not row.stack or key in alive or key in busy:
                continue
            await jobs.enqueue(
                session,
                repository=row.repository,
                pr_number=row.pr_number,
                kind="upsert",
                branch=row.branch,
                sha=row.served_sha or row.commit_sha,
                reason="missing",
            )
            counts["rebuild"] += 1
            metrics.RECONCILE_ACTIONS.labels("rebuild").inc()
            logger.warning(
                "Reconciler: preview %s#%d is running in the DB but has no "
                "running containers; rebuild enqueued",
                row.repository,
                row.pr_number,
            )

    if containers is not None:
        await step("missing", missing)

    # 3b. Traefik ↔ edge networks (W2.1) ------------------------------------
    # Recreating the Traefik container drops the connections the backend
    # made after `up`; re-attach it to every live preview's edge network.
    if containers is not None:
        projects = sorted(
            {
                str(c["project"])
                for c in containers
                if c.get("status") == "running" and c.get("project")
            }
        )
        if projects:
            try:
                counts["traefik_attached"] = int(
                    await docker.ensure_traefik_edges(projects) or 0
                )
            except Exception:  # noqa: BLE001 - steps are isolated
                counts["errors"] += 1
                logger.warning(
                    "Reconciler: Traefik edge re-attach failed", exc_info=True
                )

    # 4. Stuck builds ----------------------------------------------------------
    stuck: list[PreviewEnvironment] = []

    async def stuck_builds(session: Any) -> None:
        cutoff = datetime.now(timezone.utc) - STUCK_BUILD_AFTER
        running = await _active_job_keys(session, jobs.RUNNING)
        rows = (
            await session.execute(
                select(PreviewEnvironment).where(
                    PreviewEnvironment.status == "building"
                )
            )
        ).scalars().all()
        for row in rows:
            updated = _aware(row.updated_at)
            if updated is None or updated >= cutoff:
                continue
            if _key(row.repository, row.pr_number) in running:
                continue
            row.status = "failed"
            row.failure_reason = STUCK_REASON
            stuck.append(row)
            counts["stuck_failed"] += 1
            metrics.RECONCILE_ACTIONS.labels("stuck_failed").inc()
            logger.warning(
                "Reconciler: preview %s#%d stuck in building; marked failed",
                row.repository,
                row.pr_number,
            )
        await session.commit()
        for row in stuck:
            owner, repo = _split(row.repository)
            ctx = NotifyContext(owner, repo, row.pr_number, row.commit_sha, row)
            try:
                await gh().notifier.failed(
                    ctx,
                    STUCK_REASON,
                    None,
                    last_good_url=row.url if row.served_sha else None,
                    last_good_sha=row.served_sha,
                )
            except Exception:  # noqa: BLE001 - feedback is best-effort
                logger.warning(
                    "Reconciler: failed notification for %s#%d did not post",
                    row.repository,
                    row.pr_number,
                    exc_info=True,
                )
        # Notifiers may set comment_id/deployment_id; committed by step().

    await step("stuck", stuck_builds)

    # 5. Garbage collection ----------------------------------------------------
    try:
        swept = await docker.sweep_stale_images(
            max_age_days=settings.image_retention_days
        )
        counts["images_swept"] = len(swept or [])
    except Exception:  # noqa: BLE001
        counts["errors"] += 1
        logger.warning("Reconciler: image sweep failed", exc_info=True)

    try:
        await docker.prune_build_cache(settings.build_cache_keep_gb)
    except Exception:  # noqa: BLE001
        counts["errors"] += 1
        logger.warning("Reconciler: build cache prune failed", exc_info=True)

    # Isolated builders (H3): drop the builder (container, state volume,
    # cache) of every repo with no preview containers, no building/running
    # row and no queued job; prune the cache of the others. Skipped when
    # the daemon could not be listed (never remove on missing evidence).
    async def builders(session: Any) -> None:
        assert containers is not None
        live = {str(c["repo"]) for c in containers if c.get("repo")}
        rows = (
            await session.execute(
                select(PreviewEnvironment.repository).where(
                    PreviewEnvironment.status.in_(ACTIVE_STATUSES)
                )
            )
        ).all()
        live |= {str(repo).strip().lower() for (repo,) in rows}
        live |= {repo for repo, _ in await _active_job_keys(session, jobs.PENDING, jobs.RUNNING)}
        removed = await docker.gc_builders(live, settings.build_cache_keep_gb)
        counts["builders_removed"] = len(removed or [])

    if containers is not None:
        await step("builders", builders)

    async def prune_rows(session: Any) -> None:
        now = datetime.now(timezone.utc)
        deliveries = await session.execute(
            delete(Delivery).where(Delivery.received_at < now - DELIVERY_RETENTION)
        )
        finished = await session.execute(
            delete(Job).where(
                Job.status.in_(FINISHED_JOB_STATUSES),
                Job.updated_at < now - FINISHED_JOB_RETENTION,
            )
        )
        counts["deliveries_pruned"] = int(deliveries.rowcount or 0)
        counts["jobs_pruned"] = int(finished.rowcount or 0)

    await step("prune", prune_rows)

    # 6. Disk guard + gauge -----------------------------------------------------
    low = disk_guard_reason(settings)
    if low:
        logger.warning("Reconciler: %s", low.replace("; preview not built", ""))

    async def gauge(session: Any) -> None:
        active = (
            await session.execute(
                select(func.count())
                .select_from(PreviewEnvironment)
                .where(PreviewEnvironment.status.in_(ACTIVE_STATUSES))
            )
        ).scalar_one()
        metrics.ACTIVE_PREVIEWS.set(active)
        counts["active"] = int(active)

    await step("gauge", gauge)

    logger.info("Reconciler pass: %s", counts)
    return counts


async def _loop(interval: float) -> None:
    while True:
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop must survive any pass
            logger.exception("Reconciler pass crashed")
        if interval <= 0:
            return
        await asyncio.sleep(interval)


async def start() -> None:
    """Spawn the loop: one pass now, then every ``reconcile_interval`` s."""
    global _task  # noqa: PLW0603
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(
        _loop(get_settings().reconcile_interval), name="ephemeral-reconciler"
    )


async def stop(timeout: float = 60.0) -> None:
    """Cancel the loop and wait (bounded) for it to unwind."""
    global _task  # noqa: PLW0603
    task, _task = _task, None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass
    except Exception:  # noqa: BLE001
        logger.warning("Reconciler stopped with an error", exc_info=True)

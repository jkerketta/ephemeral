"""Durable job worker (plan C1, R17).

The webhook only inserts ``jobs`` rows (``app.services.jobs.enqueue``);
this module is the single consumer. One supervisor task polls every
``worker_poll_interval`` seconds (or sooner, when :func:`notify` is
called after an enqueue or a job finishes) for runnable jobs
(``status=pending AND run_after<=now``, oldest first), claims each
atomically (``UPDATE … WHERE id=:id AND status='pending'``; on
PostgreSQL the candidate scan also takes ``FOR UPDATE SKIP LOCKED``),
and runs up to ``max_concurrent_builds`` of them concurrently.

Per-PR ordering: at most one job per ``(repository, pr_number)`` runs at
a time, and only the *oldest* pending job of a key is ever eligible — a
newer job for the same PR waits for the older one to finish (or for its
retry backoff to elapse) instead of overtaking it.

Outcomes:
- ``create_preview`` → ``created``: ``done``; ``superseded``:
  ``superseded``; ``failed``: ``done`` (the pipeline already persisted the
  failure and notified GitHub — build failures are never retried).
- ``teardown_preview`` → any returned status: ``done``.
- An upsert is skipped as ``superseded`` when a newer pending/running job
  exists for the same PR.
- An unexpected exception: ``attempts+1``, ``last_error`` (scrubbed and
  truncated), ``run_after = now + 30s/120s/600s``; after
  ``job_max_attempts`` the job is ``dead`` (logged at ERROR).

Lifecycle (app.main lifespan): :func:`start` first returns jobs a dead
process left ``running`` to ``pending`` (attempts unchanged), then spawns
the supervisor. :func:`stop` stops claiming, waits for in-flight jobs up
to ``timeout``, then cancels the rest and returns them to ``pending`` so
they rerun after restart.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import metrics
from app.config import get_settings
from app.database import async_session
from app.models import Job
from app.services.docker import DockerService, scrub_secrets
from app.services.jobs import (
    DEAD,
    DONE,
    NON_ACTIVITY_REASONS,
    PENDING,
    RUNNING,
    SUPERSEDED,
)

logger = logging.getLogger(__name__)

# Retry delays after the 1st, 2nd and 3rd+ unexpected failure.
BACKOFF_SECONDS: tuple[int, ...] = (30, 120, 600)
LAST_ERROR_MAX_CHARS = 500
# Upper bound on pending rows inspected per poll (queue stays small:
# enqueue coalesces per PR).
CLAIM_SCAN_LIMIT = 500
# How long stop() waits for the supervisor to finish an in-progress poll.
_SUPERVISOR_STOP_GRACE_SECONDS = 5.0

_TOKEN_PATTERN = re.compile(r"\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{8,}")


@dataclass(frozen=True)
class JobSpec:
    """Immutable snapshot of a claimed job (ORM rows stay in their session)."""

    id: int
    repository: str
    pr_number: int
    kind: str
    branch: str | None
    sha: str | None
    attempts: int
    reason: str | None = None

    @property
    def key(self) -> tuple[str, int]:
        return job_key(self.repository, self.pr_number)


def job_key(repository: str, pr_number: int) -> tuple[str, int]:
    """Serialization key: GitHub repo names are case-insensitive."""
    return (repository.lower(), pr_number)


_supervisor: asyncio.Task[None] | None = None
_stopping: asyncio.Event | None = None
_wake: asyncio.Event | None = None
# job id -> (task, key) for jobs currently executing.
_inflight: dict[int, tuple[asyncio.Task[None], tuple[str, int]]] = {}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime:
    """SQLite returns naive datetimes (stored UTC); PostgreSQL aware ones."""
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def safe_error(exc: BaseException) -> str:
    """One-line, credential-scrubbed, truncated description of ``exc``."""
    text = f"{type(exc).__name__}: {exc}"
    text = _TOKEN_PATTERN.sub("***", scrub_secrets(text))
    text = " ".join(text.split())
    return text[:LAST_ERROR_MAX_CHARS]


def backoff_for(attempts: int) -> timedelta:
    """Delay before retry number ``attempts`` (1-based)."""
    index = min(max(attempts, 1), len(BACKOFF_SECONDS)) - 1
    return timedelta(seconds=BACKOFF_SECONDS[index])


def notify() -> None:
    """Wake the supervisor early (after an enqueue or a finished job)."""
    if _wake is not None:
        _wake.set()


def is_running() -> bool:
    return _supervisor is not None and not _supervisor.done()


# ---------------------------------------------------------------------------
# Queue operations
# ---------------------------------------------------------------------------


async def recover_running_jobs() -> int:
    """Return jobs left ``running`` by a dead process to ``pending``."""
    async with async_session() as session:
        result = await session.execute(
            update(Job)
            .where(Job.status == RUNNING)
            .values(status=PENDING)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
    count = result.rowcount or 0
    if count:
        logger.warning(
            "Worker recovery: %d job(s) left running by a previous process "
            "returned to pending",
            count,
        )
    return count


async def _candidates(session: AsyncSession) -> list[Job]:
    stmt = (
        select(Job)
        .where(Job.status == PENDING)
        .order_by(Job.id)
        .limit(CLAIM_SCAN_LIMIT)
    )
    connection = await session.connection()
    if connection.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    return list((await session.execute(stmt)).scalars().all())


async def claim_jobs(limit: int, busy_keys: set[tuple[str, int]]) -> list[JobSpec]:
    """Atomically claim up to ``limit`` runnable jobs.

    Only the oldest pending job of each PR key is eligible, and keys in
    ``busy_keys`` (already executing) are skipped entirely.
    """
    if limit <= 0:
        return []
    now = _utcnow()
    claimed: list[JobSpec] = []
    async with async_session() as session:
        seen = set(busy_keys)
        for job in await _candidates(session):
            key = job_key(job.repository, job.pr_number)
            if key in seen:
                continue
            seen.add(key)  # older pending job gates every newer one
            if _as_utc(job.run_after) > now:
                continue
            result = await session.execute(
                update(Job)
                .where(Job.id == job.id, Job.status == PENDING)
                .values(status=RUNNING, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                continue
            claimed.append(
                JobSpec(
                    id=job.id,
                    repository=job.repository,
                    pr_number=job.pr_number,
                    kind=job.kind,
                    branch=job.branch,
                    sha=job.sha,
                    attempts=job.attempts or 0,
                    reason=job.reason,
                )
            )
            if len(claimed) >= limit:
                break
        await session.commit()
    return claimed


async def _has_newer_job(spec: JobSpec) -> bool:
    """A newer pending/running job for the same PR makes an upsert moot."""
    async with async_session() as session:
        rows = await session.execute(
            select(Job.repository).where(
                Job.pr_number == spec.pr_number,
                Job.id > spec.id,
                Job.status.in_((PENDING, RUNNING)),
            )
        )
        return any(
            repository.lower() == spec.repository.lower()
            for repository in rows.scalars()
        )


async def _set_status(job_id: int, **values: object) -> None:
    async with async_session() as session:
        await session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(updated_at=_utcnow(), **values)
            .execution_options(synchronize_session=False)
        )
        await session.commit()


async def _requeue(job_ids: list[int]) -> None:
    if not job_ids:
        return
    async with async_session() as session:
        await session.execute(
            update(Job)
            .where(Job.id.in_(job_ids), Job.status == RUNNING)
            .values(status=PENDING, updated_at=_utcnow())
            .execution_options(synchronize_session=False)
        )
        await session.commit()


# ---------------------------------------------------------------------------
# Job execution
# ---------------------------------------------------------------------------


async def _perform(spec: JobSpec) -> str | None:
    """Run the pipeline for one job in its own session; return its status."""
    from app.routers.webhook import get_github_service  # avoid import cycle

    owner, repo = spec.repository.split("/", 1)
    service = get_github_service()
    async with async_session() as session:
        docker_service = DockerService(db_session=session)
        if spec.kind == "upsert":
            result = await service.create_preview(
                owner,
                repo,
                spec.pr_number,
                spec.branch or "",
                spec.sha or "",
                docker_service=docker_service,
                reset_ttl=spec.reason not in NON_ACTIVITY_REASONS,
            )
        else:
            result = await service.teardown_preview(
                owner, repo, spec.pr_number,
                docker_service=docker_service,
                reason=spec.reason or "unknown",
            )
        await session.commit()
    return (result or {}).get("status")


async def _record_failure(spec: JobSpec, exc: Exception) -> str:
    """Schedule a retry (``retry``) or give up (``dead``); return the outcome."""
    settings = get_settings()
    attempts = spec.attempts + 1
    error = safe_error(exc)
    if attempts >= max(settings.job_max_attempts, 1):
        await _set_status(spec.id, status=DEAD, attempts=attempts, last_error=error)
        metrics.JOBS.labels(kind=spec.kind, outcome="dead").inc()
        logger.error(
            "Job %d (%s repo=%s pr=%d) is dead after %d attempt(s): %s",
            spec.id,
            spec.kind,
            spec.repository,
            spec.pr_number,
            attempts,
            error,
        )
        return "dead"
    delay = backoff_for(attempts)
    await _set_status(
        spec.id,
        status=PENDING,
        attempts=attempts,
        last_error=error,
        run_after=_utcnow() + delay,
    )
    metrics.JOBS.labels(kind=spec.kind, outcome="retry").inc()
    logger.warning(
        "Job %d (%s repo=%s pr=%d) failed (attempt %d), retrying in %ds: %s",
        spec.id,
        spec.kind,
        spec.repository,
        spec.pr_number,
        attempts,
        int(delay.total_seconds()),
        error,
    )
    return "retry"


async def execute_job(spec: JobSpec) -> str:
    """Run one claimed job to a recorded outcome; return the outcome label."""
    if spec.kind == "upsert" and await _has_newer_job(spec):
        await _set_status(spec.id, status=SUPERSEDED)
        metrics.JOBS.labels(kind=spec.kind, outcome="superseded").inc()
        logger.info(
            "Job %d upsert repo=%s pr=%d superseded by a newer job",
            spec.id,
            spec.repository,
            spec.pr_number,
        )
        return "superseded"

    try:
        status = await _perform(spec)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - recorded and retried
        return await _record_failure(spec, exc)

    if spec.kind == "upsert" and status == "superseded":
        final, outcome = SUPERSEDED, "superseded"
    elif status == "failed":
        # Failure already persisted + notified by the pipeline: no retry.
        final, outcome = DONE, "failed"
    else:
        final, outcome = DONE, "done"
    await _set_status(spec.id, status=final)
    metrics.JOBS.labels(kind=spec.kind, outcome=outcome).inc()
    logger.info(
        "Job %d %s repo=%s pr=%d finished: %s",
        spec.id,
        spec.kind,
        spec.repository,
        spec.pr_number,
        status,
    )
    return outcome


def _on_job_done(job_id: int, task: asyncio.Task[None]) -> None:
    _inflight.pop(job_id, None)
    notify()
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        # Bookkeeping itself failed (e.g. DB down): the row stays running
        # and crash recovery returns it to pending on the next start().
        logger.error("Worker job %d crashed", job_id, exc_info=exc)


async def _run_and_discard(spec: JobSpec) -> None:
    await execute_job(spec)


def _spawn(spec: JobSpec) -> None:
    task = asyncio.create_task(_run_and_discard(spec), name=f"ephemeral-job-{spec.id}")
    _inflight[spec.id] = (task, spec.key)
    task.add_done_callback(lambda t, job_id=spec.id: _on_job_done(job_id, t))


async def poll_once() -> int:
    """Claim and spawn as many runnable jobs as there are free slots."""
    free = max(get_settings().max_concurrent_builds, 1) - len(_inflight)
    busy = {key for _task, key in _inflight.values()}
    claimed = await claim_jobs(free, busy)
    for spec in claimed:
        _spawn(spec)
    return len(claimed)


async def _supervise(stopping: asyncio.Event, wake: asyncio.Event) -> None:
    interval = max(get_settings().worker_poll_interval, 0.01)
    while not stopping.is_set():
        wake.clear()
        try:
            await poll_once()
        except Exception:  # noqa: BLE001 - keep polling through DB blips
            logger.exception("Worker poll failed")
        if stopping.is_set():
            break
        try:
            await asyncio.wait_for(wake.wait(), timeout=interval)
        except TimeoutError:
            pass


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


async def start() -> None:
    """Recover crashed jobs, then spawn the supervisor (returns at once)."""
    global _supervisor, _stopping, _wake  # noqa: PLW0603
    if is_running():
        return
    try:
        await recover_running_jobs()
    except Exception:  # noqa: BLE001 - never block boot; the loop retries
        logger.exception("Worker crash recovery failed")
    _stopping = asyncio.Event()
    _wake = asyncio.Event()
    _supervisor = asyncio.create_task(
        _supervise(_stopping, _wake), name="ephemeral-worker"
    )
    logger.info("Job worker started")


async def stop(timeout: float = 60.0) -> None:
    """Stop claiming, drain in-flight jobs for ``timeout`` s, requeue the rest."""
    global _supervisor, _stopping, _wake  # noqa: PLW0603
    supervisor = _supervisor
    if supervisor is None:
        return
    if _stopping is not None:
        _stopping.set()
    notify()
    done, _pending = await asyncio.wait(
        {supervisor}, timeout=_SUPERVISOR_STOP_GRACE_SECONDS
    )
    if not done:
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)

    tasks = {task for task, _key in _inflight.values()}
    if tasks:
        logger.info(
            "Worker shutdown: waiting up to %.0fs for %d in-flight job(s)",
            timeout,
            len(tasks),
        )
        _done, pending = await asyncio.wait(tasks, timeout=timeout)
        interrupted = [
            job_id for job_id, (task, _key) in list(_inflight.items()) if task in pending
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            await _requeue(interrupted)
        except Exception:  # noqa: BLE001 - start() recovery covers it
            logger.exception("Could not requeue interrupted jobs %s", interrupted)
        if interrupted:
            logger.warning(
                "Worker shutdown: %d job(s) interrupted and returned to pending",
                len(interrupted),
            )
    _inflight.clear()
    _supervisor = _stopping = _wake = None
    logger.info("Job worker stopped")

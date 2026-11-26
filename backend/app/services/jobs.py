"""Durable job queue contract (plan C1).

Producers (webhook, reconciler, admin CLI) call :func:`enqueue` with an
open session and commit themselves. The worker (``app.services.worker``)
is the only consumer.

Coalescing rules (applied at enqueue time so the queue stays small):
- a new ``upsert`` supersedes older *pending* upserts for the same PR;
- a new ``destroy`` supersedes every older *pending* job for the PR.
Running jobs are never touched here; the worker re-checks the PR head
before acting on an upsert.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Delivery, Job

JOB_KINDS = ("upsert", "destroy")
# Why a job was enqueued. Webhook: PR action names; reconciler: ttl,
# orphan, missing; admin CLI: admin; installation teardown: installation.
REASONS = (
    "opened",
    "synchronize",
    "reopened",
    "ready_for_review",
    "labeled",
    "closed",
    "unlabeled",
    "draft",
    "installation",
    "ttl",
    "orphan",
    "missing",
    "admin",
)
# Upserts with these reasons are not PR activity: they must not reset the
# preview's TTL clock (``PreviewEnvironment.last_push_at``).
NON_ACTIVITY_REASONS = ("missing", "admin")
PENDING, RUNNING, DONE, SUPERSEDED, DEAD = (
    "pending",
    "running",
    "done",
    "superseded",
    "dead",
)


async def enqueue(
    session: AsyncSession,
    *,
    repository: str,
    pr_number: int,
    kind: str,
    branch: str | None = None,
    sha: str | None = None,
    delivery_id: str | None = None,
    reason: str | None = None,
) -> Job:
    """Insert a pending job and supersede what it makes obsolete.

    The caller owns the transaction (commit after enqueue).
    """
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    if reason is not None and reason not in REASONS:
        raise ValueError(f"unknown job reason {reason!r}")
    superseded_kinds = ("upsert",) if kind == "upsert" else JOB_KINDS
    await session.execute(
        update(Job)
        .where(
            Job.repository == repository,
            Job.pr_number == pr_number,
            Job.status == PENDING,
            Job.kind.in_(superseded_kinds),
        )
        .values(status=SUPERSEDED)
    )
    job = Job(
        repository=repository,
        pr_number=pr_number,
        kind=kind,
        branch=branch,
        sha=sha,
        delivery_id=delivery_id,
        reason=reason,
        status=PENDING,
        attempts=0,
    )
    session.add(job)
    await session.flush()
    return job


DELIVERY_TTL = timedelta(hours=24)


async def prune_deliveries(
    session: AsyncSession, older_than: timedelta = DELIVERY_TTL
) -> int:
    """Delete replay-protection rows older than ``older_than``.

    Called periodically by the reconciler; the caller commits. Returns
    the number of rows removed.
    """
    cutoff = datetime.now(timezone.utc) - older_than
    result = await session.execute(
        delete(Delivery)
        .where(Delivery.received_at < cutoff)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0

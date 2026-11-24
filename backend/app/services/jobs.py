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

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Job

JOB_KINDS = ("upsert", "destroy")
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
) -> Job:
    """Insert a pending job and supersede what it makes obsolete.

    The caller owns the transaction (commit after enqueue).
    """
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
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
        status=PENDING,
        attempts=0,
    )
    session.add(job)
    await session.flush()
    return job

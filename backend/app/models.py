"""Database models for Ephemeral."""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class PreviewEnvironment(Base):
    """Tracks preview environments created for pull requests."""

    __tablename__ = "preview_environments"
    # One preview per (repo, PR). The name is shared with the startup
    # guard in database.py that adds the index to pre-existing tables.
    __table_args__ = (
        Index(
            "uq_preview_repo_pr", "repository", "pr_number", unique=True
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    pr_number: Mapped[int] = mapped_column(index=True)
    repository: Mapped[str] = mapped_column(String(255))
    branch: Mapped[str] = mapped_column(String(255))
    commit_sha: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    container_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_tag: Mapped[str | None] = mapped_column(String(128), nullable=True)
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    stack: Mapped[bool] = mapped_column(default=False)
    # V2 Phase B: what is actually being served vs. the latest requested
    # commit (a failed rebuild keeps the last good one live), why the last
    # attempt failed, a sanitized log tail, and the sticky GitHub objects.
    served_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    log_tail: Mapped[str | None] = mapped_column(Text, nullable=True)
    comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    deployment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Last real PR activity (webhook-driven opened/synchronize/reopened);
    # reconciler/admin rebuilds do not touch it. The reconciler destroys
    # previews idle longer than PREVIEW_TTL_HOURS.
    last_push_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Job(Base):
    """Durable work item: one upsert/destroy for a (repository, PR).

    Webhooks only insert rows (``app.services.jobs.enqueue``); the worker
    claims pending rows, coalesces per PR, and records the outcome.
    Statuses: pending, running, done, superseded, dead.
    """

    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_status_run_after", "status", "run_after"),
        Index("ix_jobs_key", "repository", "pr_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repository: Mapped[str] = mapped_column(String(255))  # owner/repo as sent
    pr_number: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))  # upsert | destroy
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    delivery_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Why the job exists (jobs.REASONS); labels the teardown metric and
    # keeps reconciler rebuilds from resetting the TTL clock.
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Delivery(Base):
    """Durable replay protection (24 h TTL): X-GitHub-Delivery IDs seen and
    the SHA-256 of each verified body.

    The delivery header is not covered by the HMAC, so whoever captured one
    signed delivery could replay it under a fresh ID; the body hash catches
    that. Rows written before revision 0003 have no hash (NULL).
    """

    __tablename__ = "deliveries"
    __table_args__ = (
        Index("uq_deliveries_body_sha256", "body_sha256", unique=True),
    )

    delivery_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    repository: Mapped[str | None] = mapped_column(String(255), nullable=True)
    body_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

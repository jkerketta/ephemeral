"""Async SQLAlchemy database engine and session factory."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from pathlib import Path

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

engine = create_async_engine(settings.database_url, echo=settings.debug)

async_session = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""

    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency that provides a database session."""
    async with async_session() as session:
        yield session


BASELINE_REVISION = "0001_baseline"
_BACKEND_DIR = Path(__file__).resolve().parent.parent


def _migrate(sync_conn: Connection) -> None:
    """Upgrade to head; legacy (pre-Alembic) installs are guarded then stamped."""
    import app.models  # noqa: F401  (register all tables on Base.metadata)

    cfg = AlembicConfig(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "migrations"))
    cfg.attributes["connection"] = sync_conn
    tables = set(sa_inspect(sync_conn).get_table_names())
    if "preview_environments" in tables and "alembic_version" not in tables:
        _ensure_late_columns(sync_conn)
        _ensure_unique_preview_key(sync_conn)
        Base.metadata.create_all(sync_conn)  # jobs/deliveries on old installs
        alembic_command.stamp(cfg, BASELINE_REVISION)
        logger.info("Stamped legacy database at %s", BASELINE_REVISION)
    else:
        alembic_command.upgrade(cfg, "head")


async def init_db(
    target_engine: AsyncEngine | None = None,
    *,
    connect_retries: int = 1,
    retry_delay: float = 2.0,
) -> None:
    """Bring the schema to the Alembic head on startup.

    Fresh databases are built by the migrations. Legacy installs (tables
    but no ``alembic_version``) get the old column/index guards and are
    then stamped at the baseline.

    A cold-start race with the database container (connection refused)
    is retried ``connect_retries`` times before giving up, so a slow
    Postgres does not crash-loop the backend on first boot.
    """
    target = target_engine or engine
    attempts = connect_retries + 1
    for attempt in range(1, attempts + 1):
        try:
            async with target.begin() as conn:
                await conn.run_sync(_migrate)
            return
        except OperationalError as exc:
            if attempt >= attempts:
                raise
            logger.warning(
                "Database not ready (attempt %d/%d): %s — retrying in %.1fs",
                attempt,
                attempts,
                exc.orig if exc.orig is not None else exc,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)


# Columns added to preview_environments after the initial Phase-1 schema,
# mapped to the ALTER TABLE fragment that backfills them for legacy
# databases (create_all never alters existing tables).
_LATE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("image_tag", "ALTER TABLE preview_environments ADD COLUMN image_tag VARCHAR(128)"),
    ("stack", "ALTER TABLE preview_environments ADD COLUMN stack BOOLEAN NOT NULL DEFAULT FALSE"),
    ("served_sha", "ALTER TABLE preview_environments ADD COLUMN served_sha VARCHAR(40)"),
    ("failure_reason", "ALTER TABLE preview_environments ADD COLUMN failure_reason TEXT"),
    ("log_tail", "ALTER TABLE preview_environments ADD COLUMN log_tail TEXT"),
    ("comment_id", "ALTER TABLE preview_environments ADD COLUMN comment_id BIGINT"),
    ("deployment_id", "ALTER TABLE preview_environments ADD COLUMN deployment_id BIGINT"),
    ("last_push_at", "ALTER TABLE preview_environments ADD COLUMN last_push_at TIMESTAMP WITH TIME ZONE"),
)


def _ensure_late_columns(sync_conn: Connection) -> None:
    """Backfill any known-late columns missing from legacy tables."""
    inspector = sa_inspect(sync_conn)
    if "preview_environments" not in inspector.get_table_names():
        return  # fresh database; create_all already created it complete
    columns = {col["name"] for col in inspector.get_columns("preview_environments")}
    for name, ddl in _LATE_COLUMNS:
        if name in columns:
            continue
        sync_conn.execute(text(ddl))
        logger.info(
            "Added missing '%s' column to preview_environments", name
        )


UNIQUE_PREVIEW_INDEX = "uq_preview_repo_pr"

# Keep the newest row per (repository, pr_number): non-NULL updated_at
# first (Postgres sorts NULLs first under DESC, SQLite last), then the
# newest updated_at/created_at, then id as a deterministic tie-break.
# Window functions work on Postgres and SQLite >= 3.25.
_DEDUPE_PREVIEWS_SQL = """
DELETE FROM preview_environments WHERE id IN (
    SELECT id FROM (
        SELECT id, ROW_NUMBER() OVER (
            PARTITION BY repository, pr_number
            ORDER BY
                CASE WHEN updated_at IS NULL THEN 1 ELSE 0 END,
                updated_at DESC,
                created_at DESC,
                id DESC
        ) AS rn
        FROM preview_environments
    ) ranked
    WHERE rn > 1
)
"""


def _ensure_unique_preview_key(sync_conn: Connection) -> None:
    """Idempotently enforce UNIQUE (repository, pr_number) on old tables.

    ``create_all`` adds the index to fresh tables only. Tables created by
    older releases may already hold duplicate rows (there was no
    constraint), which would make the index creation fail — so the
    duplicates are dropped first, keeping the newest per key.
    """
    inspector = sa_inspect(sync_conn)
    if "preview_environments" not in inspector.get_table_names():
        return  # model not registered on this metadata; nothing to guard
    indexes = {ix["name"] for ix in inspector.get_indexes("preview_environments")}
    if UNIQUE_PREVIEW_INDEX in indexes:
        return
    deleted = sync_conn.execute(text(_DEDUPE_PREVIEWS_SQL)).rowcount
    if deleted:
        logger.warning(
            "Removed %d duplicate preview_environments row(s) before adding "
            "the unique (repository, pr_number) index",
            deleted,
        )
    sync_conn.execute(
        text(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {UNIQUE_PREVIEW_INDEX} "
            "ON preview_environments (repository, pr_number)"
        )
    )
    logger.info("Ensured unique index %s", UNIQUE_PREVIEW_INDEX)

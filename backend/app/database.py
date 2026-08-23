"""Async SQLAlchemy database engine and session factory."""

import logging
from collections.abc import AsyncGenerator

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.engine import Connection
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

engine = create_async_engine(settings.database_url, echo=True)

async_session = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""

    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency that provides a database session."""
    async with async_session() as session:
        yield session


async def init_db(target_engine: AsyncEngine | None = None) -> None:
    """Create all tables on startup and apply minimal upgrade guards.

    ``Base.metadata.create_all`` never ALTERs existing tables, so columns
    added in later releases are backfilled here for databases created by
    older versions (upgrades would otherwise crash on first write).
    """
    target = target_engine or engine
    async with target.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_stack_column)


def _ensure_stack_column(sync_conn: Connection) -> None:
    """Add the ``stack`` column to legacy preview_environments tables."""
    inspector = sa_inspect(sync_conn)
    if "preview_environments" not in inspector.get_table_names():
        return  # fresh database; create_all already created it with the column
    columns = {col["name"] for col in inspector.get_columns("preview_environments")}
    if "stack" not in columns:
        sync_conn.execute(
            text(
                "ALTER TABLE preview_environments "
                "ADD COLUMN stack BOOLEAN NOT NULL DEFAULT FALSE"
            )
        )
        logger.info("Added missing 'stack' column to preview_environments")

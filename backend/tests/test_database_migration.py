"""Tests for the startup migration guard in init_db."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import create_async_engine

from app.database import init_db
from app.models import PreviewEnvironment

LEGACY_TABLE_SQL = """
CREATE TABLE preview_environments (
    id VARCHAR(36) PRIMARY KEY,
    pr_number INTEGER,
    repository VARCHAR(255),
    branch VARCHAR(255),
    commit_sha VARCHAR(40),
    status VARCHAR(20),
    container_id VARCHAR(64),
    image_tag VARCHAR(128),
    url VARCHAR(512),
    created_at TIMESTAMP,
    updated_at TIMESTAMP
)
"""

# Pre-Phase-3 shape: no ``stack`` and no ``image_tag``.
PHASE1_TABLE_SQL = """
CREATE TABLE preview_environments (
    id VARCHAR(36) PRIMARY KEY,
    pr_number INTEGER,
    repository VARCHAR(255),
    branch VARCHAR(255),
    commit_sha VARCHAR(40),
    status VARCHAR(20),
    container_id VARCHAR(64),
    url VARCHAR(512),
    created_at TIMESTAMP,
    updated_at TIMESTAMP
)
"""


class TestLegacyColumnMigrationGuard:
    """create_all never ALTERs existing tables; init_db must backfill every
    column added after the initial schema for databases created before
    those releases (currently ``stack`` and ``image_tag``)."""

    @pytest.mark.asyncio
    async def test_backfills_all_late_columns_on_phase1_table(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "phase1.db"
        conn = sqlite3.connect(db_file)
        conn.execute(PHASE1_TABLE_SQL)
        conn.commit()
        conn.close()

        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        try:
            await init_db(engine)

            # Both drifted columns must exist...
            async with engine.connect() as db_conn:

                def _columns(sync_conn):  # type: ignore[no-untyped-def]
                    from sqlalchemy import inspect as sa_inspect

                    inspector = sa_inspect(sync_conn)
                    return {
                        c["name"]
                        for c in inspector.get_columns("preview_environments")
                    }

                columns = await db_conn.run_sync(_columns)

            assert {"stack", "image_tag"} <= columns

            # ...and the exact ORM write that used to crash on legacy
            # databases (first insert includes image_tag) must succeed.
            async with engine.begin() as db_conn:
                await db_conn.execute(
                    insert(PreviewEnvironment).values(
                        pr_number=1,
                        repository="owner/repo",
                        branch="main",
                        commit_sha="abc123",
                        image_tag="ephemeral-preview:abc123",
                    )
                )
            async with engine.connect() as db_conn:
                sha, tag = (
                    await db_conn.execute(
                        select(
                            PreviewEnvironment.commit_sha,
                            PreviewEnvironment.image_tag,
                        )
                    )
                ).one()

            assert sha == "abc123"
            assert tag == "ephemeral-preview:abc123"
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_image_tag_is_nullable_after_backfill(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "phase1-null.db"
        conn = sqlite3.connect(db_file)
        conn.execute(PHASE1_TABLE_SQL)
        conn.commit()
        conn.close()

        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        try:
            await init_db(engine)

            # Stack previews leave image_tag NULL; the backfilled column
            # must be nullable so stack writes persist.
            async with engine.begin() as db_conn:
                await db_conn.execute(
                    insert(PreviewEnvironment).values(
                        pr_number=2,
                        repository="owner/repo",
                        branch="feat",
                        commit_sha="def456",
                        image_tag=None,
                    )
                )
            async with engine.connect() as db_conn:
                tag = (
                    await db_conn.execute(select(PreviewEnvironment.image_tag))
                ).scalars().one()

            assert tag is None
        finally:
            await engine.dispose()


class TestStackColumnMigrationGuard:
    """create_all never ALTERs existing tables; init_db must backfill the
    ``stack`` column for databases created before Phase 4."""

    @pytest.mark.asyncio
    async def test_backfills_stack_column_on_legacy_table(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "legacy.db"
        conn = sqlite3.connect(db_file)
        conn.execute(LEGACY_TABLE_SQL)
        conn.commit()
        conn.close()

        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        try:
            await init_db(engine)

            # The column exists and the ORM write path works end to end —
            # this exact write used to crash on legacy databases.
            async with engine.begin() as db_conn:
                await db_conn.execute(
                    insert(PreviewEnvironment).values(
                        pr_number=1,
                        repository="owner/repo",
                        branch="main",
                        commit_sha="abc123",
                    )
                )
            async with engine.connect() as db_conn:
                values = (
                    await db_conn.execute(select(PreviewEnvironment.stack))
                ).scalars().all()

            assert values == [False]
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_fresh_database_gets_stack_column(self, tmp_path: Path) -> None:
        db_file = tmp_path / "fresh.db"

        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        try:
            await init_db(engine)

            from app.database import Base

            def _columns(sync_conn):  # type: ignore[no-untyped-def]
                from sqlalchemy import inspect as sa_inspect

                inspector = sa_inspect(sync_conn)
                return {
                    c["name"] for c in inspector.get_columns("preview_environments")
                }

            async with engine.connect() as db_conn:
                columns = await db_conn.run_sync(_columns)

            assert "stack" in columns
        finally:
            await engine.dispose()

"""Alembic: migration/model drift, legacy stamping, idempotency."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.database import BASELINE_REVISION, Base, init_db

PHASE1_TABLE_SQL = """
CREATE TABLE preview_environments (
    id VARCHAR(36) PRIMARY KEY,
    pr_number INTEGER NOT NULL,
    repository VARCHAR(255) NOT NULL,
    branch VARCHAR(255) NOT NULL,
    commit_sha VARCHAR(40) NOT NULL,
    status VARCHAR(20) NOT NULL,
    container_id VARCHAR(64),
    url VARCHAR(512),
    created_at TIMESTAMP,
    updated_at TIMESTAMP
)
"""


def _engine(path: Path):  # type: ignore[no-untyped-def]
    return create_async_engine(f"sqlite+aiosqlite:///{path}")


async def _version(engine) -> str | None:  # type: ignore[no-untyped-def]
    async with engine.connect() as conn:
        return (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar()


@pytest.mark.asyncio
async def test_fresh_db_matches_models(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "fresh.db")
    try:
        await init_db(engine)

        def _diff(sync_conn):  # type: ignore[no-untyped-def]
            ctx = MigrationContext.configure(sync_conn)
            return compare_metadata(ctx, Base.metadata)

        async with engine.connect() as conn:
            diff = await conn.run_sync(_diff)
        assert diff == []
        assert await _version(engine) == BASELINE_REVISION
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_db_is_guarded_then_stamped(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    raw = sqlite3.connect(db_file)
    raw.execute(PHASE1_TABLE_SQL)
    raw.commit()
    raw.close()

    engine = _engine(db_file)
    try:
        await init_db(engine)

        def _inspect(sync_conn):  # type: ignore[no-untyped-def]
            insp = sa_inspect(sync_conn)
            return (
                {c["name"] for c in insp.get_columns("preview_environments")},
                set(insp.get_table_names()),
            )

        async with engine.connect() as conn:
            columns, tables = await conn.run_sync(_inspect)
        assert {"stack", "image_tag", "last_push_at", "log_tail"} <= columns
        assert {"jobs", "deliveries", "alembic_version"} <= tables
        assert await _version(engine) == BASELINE_REVISION
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_init_db_is_idempotent(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "twice.db")
    try:
        await init_db(engine)
        await init_db(engine)
        assert await _version(engine) == BASELINE_REVISION
    finally:
        await engine.dispose()

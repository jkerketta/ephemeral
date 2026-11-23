"""Startup guard enforcing UNIQUE (repository, pr_number) (fixes R14)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.database import UNIQUE_PREVIEW_INDEX, Base, init_db
from app.models import PreviewEnvironment  # registers the table


def test_model_declares_the_guarded_index() -> None:
    table = Base.metadata.tables[PreviewEnvironment.__tablename__]
    index = next(ix for ix in table.indexes if ix.name == UNIQUE_PREVIEW_INDEX)
    assert index.unique
    assert [c.name for c in index.columns] == ["repository", "pr_number"]


@pytest.mark.asyncio
async def test_guard_skips_when_table_absent(tmp_path: Path) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine as make

    from app.database import _ensure_unique_preview_key

    engine = make(f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(_ensure_unique_preview_key)
    finally:
        await engine.dispose()

# Pre-unique-key shape (current columns, no index).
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
    stack BOOLEAN NOT NULL DEFAULT 0,
    created_at TIMESTAMP,
    updated_at TIMESTAMP
)
"""

ROWS = [
    # id, pr, repo, updated_at
    ("old", 1, "o/r", "2026-01-01 00:00:00"),
    ("new", 1, "o/r", "2026-03-01 00:00:00"),
    ("null-updated", 1, "o/r", None),
    ("other-pr", 2, "o/r", "2026-01-01 00:00:00"),
    ("other-repo", 1, "o/x", "2026-01-01 00:00:00"),
]


def _legacy_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(LEGACY_TABLE_SQL)
    conn.executemany(
        "INSERT INTO preview_environments "
        "(id, pr_number, repository, branch, commit_sha, status, "
        "created_at, updated_at) VALUES (?, ?, ?, 'b', 's', 'running', "
        "'2026-01-01 00:00:00', ?)",
        ROWS,
    )
    conn.commit()
    conn.close()


def _ids(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {row[0] for row in conn.execute("SELECT id FROM preview_environments")}
    finally:
        conn.close()


def _index_names(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {
            row[1]
            for row in conn.execute("PRAGMA index_list('preview_environments')")
        }
    finally:
        conn.close()


class TestUniquePreviewKeyGuard:
    @pytest.mark.asyncio
    async def test_dedupes_keeping_newest_then_adds_index(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "legacy.db"
        _legacy_db(db_file)
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        try:
            await init_db(engine)
        finally:
            await engine.dispose()

        assert _ids(db_file) == {"new", "other-pr", "other-repo"}
        assert UNIQUE_PREVIEW_INDEX in _index_names(db_file)

        conn = sqlite3.connect(db_file)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO preview_environments (id, pr_number, "
                    "repository, branch, commit_sha, status) "
                    "VALUES ('dup', 1, 'o/r', 'b', 's', 'running')"
                )
        finally:
            conn.close()

    @pytest.mark.asyncio
    async def test_idempotent_on_restart(self, tmp_path: Path) -> None:
        db_file = tmp_path / "legacy.db"
        _legacy_db(db_file)
        for _ in range(2):
            engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
            try:
                await init_db(engine)
            finally:
                await engine.dispose()
        assert _ids(db_file) == {"new", "other-pr", "other-repo"}

    @pytest.mark.asyncio
    async def test_fresh_database_gets_index_from_model(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "fresh.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        try:
            await init_db(engine)
        finally:
            await engine.dispose()
        assert UNIQUE_PREVIEW_INDEX in _index_names(db_file)

"""Tests for the cold-start retry in init_db.

When Postgres is not yet accepting connections during a cold start,
init_db must retry once instead of crashing the process into a noisy
restart loop (compose also gates startup on a db healthcheck).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.database import init_db


class _FailedBegin:
    """Async context manager raising the cold-start connection error."""

    async def __aenter__(self) -> None:
        raise OperationalError(
            "SELECT 1", {}, Exception("connection refused")
        )

    async def __aexit__(self, *exc: object) -> bool:
        return False


class FlakyEngine:
    """Delegates to a real engine but fails the first ``failures`` begin()s."""

    def __init__(self, real: AsyncEngine, failures: int) -> None:
        self._real = real
        self._failures = failures
        self.attempts = 0

    def begin(self) -> object:
        self.attempts += 1
        if self.attempts <= self._failures:
            return _FailedBegin()
        return self._real.begin()

    async def dispose(self) -> None:
        await self._real.dispose()


class TestInitDbColdStartRetry:
    @pytest.mark.asyncio
    async def test_retries_once_when_db_not_ready_then_succeeds(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "retry.db"
        real = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        flaky = FlakyEngine(real, failures=1)

        await init_db(
            flaky,  # type: ignore[arg-type]
            connect_retries=1,
            retry_delay=0,
        )

        assert flaky.attempts == 2
        await flaky.dispose()

    @pytest.mark.asyncio
    async def test_raises_after_single_retry_when_still_down(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "down.db"
        real = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        # A closed sqlite URL cannot simulate refusal; use a proxy whose
        # begin() always fails.
        always_down = FlakyEngine(real, failures=10**9)

        with pytest.raises(OperationalError):
            await init_db(
                always_down,  # type: ignore[arg-type]
                connect_retries=1,
                retry_delay=0,
            )

        assert always_down.attempts == 2  # initial try + exactly one retry
        await always_down.dispose()

    @pytest.mark.asyncio
    async def test_no_retry_by_default_configuration_flag(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "noretry.db"
        real = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        always_down = FlakyEngine(real, failures=10**9)

        with pytest.raises(OperationalError):
            await init_db(
                always_down,  # type: ignore[arg-type]
                connect_retries=0,
                retry_delay=0,
            )

        assert always_down.attempts == 1
        await always_down.dispose()

    @pytest.mark.asyncio
    async def test_healthy_database_is_untouched_by_retry_logic(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "healthy.db"
        conn = sqlite3.connect(db_file)
        conn.close()
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")

        await init_db(engine, connect_retries=1, retry_delay=0)

        from sqlalchemy import text

        async with engine.connect() as db_conn:
            names = (
                (await db_conn.execute(text("SELECT name FROM sqlite_master")))
                .scalars()
                .all()
            )
        assert "preview_environments" in names
        await engine.dispose()

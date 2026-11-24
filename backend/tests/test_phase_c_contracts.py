"""Phase C shared contracts: job enqueue coalescing, models, metrics."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import metrics
from app.database import Base
from app.models import Delivery, Job
from app.services import jobs, reconciler, worker


@pytest.fixture
def sessions(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'c.db'}", poolclass=NullPool
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def test_enqueue_coalesces(sessions) -> None:
    engine, factory = sessions
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        a = await jobs.enqueue(s, repository="o/r", pr_number=1, kind="upsert", sha="a")
        b = await jobs.enqueue(s, repository="o/r", pr_number=1, kind="upsert", sha="b")
        other = await jobs.enqueue(s, repository="o/r", pr_number=2, kind="upsert", sha="c")
        await s.commit()
        await s.refresh(a)
        assert (a.status, b.status, other.status) == ("superseded", "pending", "pending")
        d = await jobs.enqueue(s, repository="o/r", pr_number=1, kind="destroy")
        await s.commit()
        await s.refresh(b)
        assert b.status == "superseded" and d.status == "pending"
        s.add(Delivery(delivery_id="x", repository="o/r"))
        await s.commit()
        rows = (await s.execute(select(Job))).scalars().all()
        assert len(rows) == 4
    await engine.dispose()


async def test_enqueue_rejects_unknown_kind(sessions) -> None:
    engine, factory = sessions
    async with factory() as s:
        with pytest.raises(ValueError):
            await jobs.enqueue(s, repository="o/r", pr_number=1, kind="nope")
    await engine.dispose()


async def test_stub_lifecycle_and_metrics_exist(sessions, monkeypatch) -> None:
    engine, factory = sessions
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(worker, "async_session", factory)
    await worker.start()
    await worker.stop()
    await reconciler.start()
    await reconciler.stop()
    metrics.BUILDS.labels(result="ready").inc()
    assert metrics.JOBS_PENDING is not None

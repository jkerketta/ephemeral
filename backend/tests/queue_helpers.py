"""Shared fixtures for the durable job queue (plan C1).

``queue_db`` gives a test its own SQLite file (NullPool, schema created)
and points both the webhook router and the worker at it. Import the
fixture into a test module (``from queue_helpers import queue_db``) to
use it.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401 - registers tables on Base.metadata
from app.database import Base
from app.models import Delivery, Job

SECRET = b"test-secret-for-hmac"


@pytest.fixture
def queue_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> async_sessionmaker[AsyncSession]:
    path = tmp_path / "queue.db"
    sync_engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sync_engine)
    sync_engine.dispose()
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.routers.webhook.async_session", factory)
    monkeypatch.setattr("app.services.worker.async_session", factory)
    return factory


async def all_jobs(factory: async_sessionmaker[AsyncSession]) -> list[Job]:
    async with factory() as session:
        return list((await session.execute(select(Job).order_by(Job.id))).scalars())


async def delivery_ids(factory: async_sessionmaker[AsyncSession]) -> list[str]:
    async with factory() as session:
        return list(
            (await session.execute(select(Delivery.delivery_id))).scalars()
        )


def signed_headers(
    event: str, body: bytes, delivery: str | None = None
) -> dict[str, str]:
    """Signed webhook headers; ``delivery`` defaults to a fresh GUID
    (pass ``""`` to omit the X-GitHub-Delivery header)."""
    sig = hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    headers = {
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": f"sha256={sig}",
        "Content-Type": "application/json",
    }
    if delivery is None:
        delivery = str(uuid.uuid4())
    if delivery:
        headers["X-GitHub-Delivery"] = delivery
    return headers

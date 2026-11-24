"""``python -m app.admin`` operator commands against a real SQLite DB (C5)."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import types
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import admin
from app.database import Base
from app.models import Job, PreviewEnvironment


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[async_sessionmaker[AsyncSession]]:
    # Sync fixture (the pinned pytest-asyncio predates async fixtures
    # here): build the schema on a throwaway loop, then dispose so the
    # test's own loop opens fresh connections.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'admin.db'}")

    async def setup() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(setup())
    yield async_sessionmaker(engine, expire_on_commit=False)


async def _seed(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as s:
        s.add_all(
            [
                PreviewEnvironment(
                    repository="Acme/Web",
                    pr_number=7,
                    branch="feature/x",
                    commit_sha="a" * 40,
                    served_sha="b" * 40,
                    status="running",
                    url="http://pr-7.example.test",
                ),
                PreviewEnvironment(
                    repository="acme/api",
                    pr_number=3,
                    branch="fix",
                    commit_sha="c" * 40,
                    status="failed",
                    failure_reason="build failed: " + "x" * 200 + "\nsecond line",
                ),
            ]
        )
        await s.commit()


async def _run(factory, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = await admin.run(list(argv), session_factory=factory, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.asyncio
async def test_previews_empty_and_table(factory) -> None:
    code, out, _ = await _run(factory, "previews")
    assert code == 0 and "No previews." in out
    await _seed(factory)
    code, out, _ = await _run(factory, "previews")
    assert code == 0
    lines = out.splitlines()
    assert lines[0].split()[:4] == ["REPO", "PR", "STATUS", "SERVED"]
    assert any("Acme/Web" in ln and "bbbbbbb" in ln and "running" in ln for ln in lines)
    failed = next(ln for ln in lines if "acme/api" in ln)
    assert "build failed:" in failed and "…" in failed and "second line" not in failed


@pytest.mark.asyncio
async def test_previews_json(factory) -> None:
    await _seed(factory)
    code, out, _ = await _run(factory, "previews", "--json")
    assert code == 0
    data = json.loads(out)
    assert {(d["repository"], d["pr_number"]) for d in data} == {("Acme/Web", 7), ("acme/api", 3)}
    web = next(d for d in data if d["pr_number"] == 7)
    assert web["served_sha"] == "b" * 40 and web["updated_at"]


@pytest.mark.asyncio
async def test_destroy_enqueues_with_row_spelling(factory) -> None:
    await _seed(factory)
    code, out, _ = await _run(factory, "destroy", "acme/web", "7")
    assert code == 0 and "Enqueued destroy job" in out
    async with factory() as s:
        job = (await s.execute(select(Job))).scalars().one()
    assert (job.kind, job.repository, job.pr_number, job.status) == (
        "destroy", "Acme/Web", 7, "pending"
    )
    assert f"job {job.id}" in out


@pytest.mark.asyncio
async def test_destroy_without_row_is_best_effort(factory) -> None:
    code, out, _ = await _run(factory, "destroy", "other/repo", "9")
    assert code == 0 and "best-effort" in out
    async with factory() as s:
        job = (await s.execute(select(Job))).scalars().one()
    assert job.repository == "other/repo" and job.kind == "destroy"


@pytest.mark.asyncio
async def test_rebuild_uses_row_branch_and_sha(factory) -> None:
    await _seed(factory)
    code, out, _ = await _run(factory, "rebuild", "ACME/WEB", "7")
    assert code == 0 and "aaaaaaa" in out
    async with factory() as s:
        job = (await s.execute(select(Job))).scalars().one()
    assert (job.kind, job.branch, job.sha) == ("upsert", "feature/x", "a" * 40)


@pytest.mark.asyncio
async def test_rebuild_missing_row_exits_1(factory) -> None:
    code, _, err = await _run(factory, "rebuild", "acme/web", "99")
    assert code == 1 and "no preview found" in err


@pytest.mark.parametrize(
    "argv",
    [
        ("destroy", "not-a-repo", "1"),
        ("destroy", "acme/web", "abc"),
        ("rebuild", "acme/web", "0"),
        ("bogus",),
        (),
        ("jobs", "--limit", "0"),
    ],
)
@pytest.mark.asyncio
async def test_usage_errors_exit_1(factory, argv) -> None:
    code, _, err = await _run(factory, *argv)
    assert code == 1 and err.startswith("error:")


@pytest.mark.asyncio
async def test_jobs_table_json_and_limit(factory) -> None:
    code, out, _ = await _run(factory, "jobs")
    assert code == 0 and "No jobs." in out
    await _seed(factory)
    await _run(factory, "destroy", "acme/api", "3")
    await _run(factory, "rebuild", "acme/web", "7")
    async with factory() as s:
        job = (await s.execute(select(Job).where(Job.kind == "upsert"))).scalars().one()
        job.last_error = "boom\ntrace"
        await s.commit()
    code, out, _ = await _run(factory, "jobs")
    assert code == 0 and out.splitlines()[0].startswith("ID")
    assert "boom" in out and "trace" not in out
    code, out, _ = await _run(factory, "jobs", "--json", "--limit", "1")
    data = json.loads(out)
    assert len(data) == 1 and data[0]["kind"] == "upsert"  # newest first


@pytest.mark.asyncio
async def test_reconcile_unavailable(factory, monkeypatch) -> None:
    from app.services import reconciler

    monkeypatch.delattr(reconciler, "run_once", raising=False)
    code, out, _ = await _run(factory, "reconcile")
    assert code == 1 and "reconciler not available" in out


@pytest.mark.asyncio
async def test_reconcile_async_and_sync(factory, monkeypatch) -> None:
    from app.services import reconciler

    async def run_once():
        return {"destroyed": 2}

    monkeypatch.setattr(reconciler, "run_once", run_once, raising=False)
    code, out, _ = await _run(factory, "reconcile")
    assert code == 0 and "destroyed" in out
    monkeypatch.setattr(reconciler, "run_once", lambda: None, raising=False)
    code, out, _ = await _run(factory, "reconcile")
    assert code == 0 and out.strip() == "Reconcile pass complete."


def test_main_uses_default_session_factory(monkeypatch, tmp_path) -> None:
    """main() wires app.database.async_session when no factory is given."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")

    async def setup() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(setup())
    fake_db = types.ModuleType("app.database")
    fake_db.async_session = async_sessionmaker(engine, expire_on_commit=False)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "app.database", fake_db)
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    assert admin.main(["previews"]) == 0
    assert "No previews." in buf.getvalue()
    asyncio.run(engine.dispose())

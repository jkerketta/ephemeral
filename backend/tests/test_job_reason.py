"""W5.3: job reasons (teardown metric labels, admin listing, reconciler and
webhook producers) and the TTL clock staying put on reconciler rebuilds."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from queue_helpers import all_jobs, queue_db, signed_headers  # noqa: F401
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import _run as admin_run
from test_admin import _seed as admin_seed
from test_admin import factory  # noqa: F401 - fixture
from test_caps_and_disk_guard import (  # noqa: F401 - fixture
    SHA1,
    SHA2,
    _create,
    _rows,
    _sample,
    _seed,
    _settings,
    sessions as caps_sessions,
)
from test_reconciler import (  # noqa: F401 - fixture
    _add,
    _ago,
    _container,
    _docker,
    _jobs,
    _row,
    _run,
    sessions,
)
from test_webhook_enqueue import _pr_body

from app import metrics
from app.models import Job
from app.routers import webhook
from app.services import jobs as jobs_service
from app.services import worker

Factory = async_sessionmaker[AsyncSession]


# --- enqueue ------------------------------------------------------------------


async def test_enqueue_stores_and_validates_reason(queue_db: Factory) -> None:
    async with queue_db() as session:
        job = await jobs_service.enqueue(
            session, repository="o/r", pr_number=1, kind="destroy", reason="ttl"
        )
        await session.commit()
        assert job.reason == "ttl"
        with pytest.raises(ValueError):
            await jobs_service.enqueue(
                session, repository="o/r", pr_number=1, kind="destroy", reason="bogus"
            )
        none_job = await jobs_service.enqueue(
            session, repository="o/r", pr_number=2, kind="destroy"
        )
        assert none_job.reason is None


# --- worker: teardown label + TTL flag ----------------------------------------


@pytest.fixture
def service() -> Any:
    svc = MagicMock()
    svc.create_preview = AsyncMock(return_value={"status": "created"})
    svc.teardown_preview = AsyncMock(return_value={"status": "torn_down"})
    with (
        patch("app.routers.webhook.get_github_service", return_value=svc),
        patch("app.services.worker.DockerService", MagicMock()),
    ):
        yield svc


async def _run_job(factory: Factory, **fields: Any) -> worker.JobSpec:
    async with factory() as session:
        await jobs_service.enqueue(session, repository="o/r", pr_number=1, **fields)
        await session.commit()
    [spec] = await worker.claim_jobs(1, set())
    await worker.execute_job(spec)
    return spec


@pytest.mark.parametrize("reason", ["closed", "ttl", None])
async def test_worker_passes_reason_to_teardown(
    queue_db: Factory, service: Any, reason: str | None
) -> None:
    spec = await _run_job(queue_db, kind="destroy", reason=reason)
    assert spec.reason == reason
    assert service.teardown_preview.call_args.kwargs["reason"] == (reason or "unknown")


@pytest.mark.parametrize(
    ("reason", "reset"),
    [("synchronize", True), (None, True), ("missing", False), ("admin", False)],
)
async def test_worker_reset_ttl_by_reason(
    queue_db: Factory, service: Any, reason: str | None, reset: bool
) -> None:
    await _run_job(queue_db, kind="upsert", branch="b", sha="abc", reason=reason)
    assert service.create_preview.call_args.kwargs["reset_ttl"] is reset


async def test_teardown_metric_labels_follow_job_reason(
    caps_sessions: Any, tmp_path: Any
) -> None:
    from pipeline_helpers import wire_pipeline

    from app.services.github import GitHubService

    svc = GitHubService(_settings())
    svc.notifier = AsyncMock()
    docker = MagicMock()
    docker._db = None
    wire_pipeline(svc, docker, tmp_path)
    before = {
        r: _sample("ephemeral_teardowns_total", reason=r)
        for r in ("closed", "ttl", "unknown")
    }
    for reason in ("closed", "ttl", "unknown"):
        await svc.teardown_preview("o", "r", 9, docker_service=docker, reason=reason)
    for reason, value in before.items():
        assert _sample("ephemeral_teardowns_total", reason=reason) == value + 1
    assert "unknown" in metrics.TEARDOWNS._documentation


# --- TTL clock ----------------------------------------------------------------


async def test_reconciler_rebuild_keeps_last_push_at(caps_sessions, tmp_path) -> None:
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    await _seed(caps_sessions, 42, "running", served_sha=SHA1, last_push_at=old)
    result, _s, _d = await _create(
        _settings(), caps_sessions, tmp_path, sha=SHA2, reset_ttl=False
    )
    assert result["status"] == "created"
    kept = (await _rows(caps_sessions))[42].last_push_at
    assert kept.replace(tzinfo=None) == old.replace(tzinfo=None)


async def test_webhook_push_resets_last_push_at(caps_sessions, tmp_path) -> None:
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    await _seed(caps_sessions, 42, "running", served_sha=SHA1, last_push_at=old)
    await _create(_settings(), caps_sessions, tmp_path, sha=SHA2)
    assert (await _rows(caps_sessions))[42].last_push_at.year >= 2026


async def test_rebuild_of_row_without_timestamp_still_sets_one(
    caps_sessions, tmp_path
) -> None:
    await _seed(caps_sessions, 42, "running", served_sha=SHA1)
    await _create(_settings(), caps_sessions, tmp_path, sha=SHA2, reset_ttl=False)
    assert (await _rows(caps_sessions))[42].last_push_at is not None


# --- producers ----------------------------------------------------------------


async def test_reconciler_jobs_carry_reasons(sessions) -> None:
    await _add(sessions, _row(1, last_push_at=_ago(hours=50)), _row(2))
    docker = _docker([_container("other/repo", 5), _container("owner/repo", 1)])
    await _run(sessions, docker, preview_ttl_hours=48)
    reasons = {(j.pr_number, j.kind): j.reason for j in await _jobs(sessions)}
    assert reasons == {
        (5, "destroy"): "orphan",
        (1, "destroy"): "ttl",
        (2, "upsert"): "missing",
    }


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("opened", "opened"),
        ("synchronize", "synchronize"),
        ("closed", "closed"),
        ("converted_to_draft", "draft"),
    ],
)
async def test_webhook_action_becomes_reason(
    queue_db: Factory, action: str, expected: str
) -> None:
    app = FastAPI()
    app.include_router(webhook.router)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://t")
    gh = MagicMock()
    gh.validate_webhook_signature = MagicMock()
    body = _pr_body(action)
    with patch("app.routers.webhook.get_github_service", return_value=gh):
        async with client:
            response = await client.post(
                "/webhook", content=body, headers=signed_headers("pull_request", body)
            )
    assert response.status_code == 202
    [job] = await all_jobs(queue_db)
    assert job.reason == expected


def test_unknown_action_has_no_reason() -> None:
    assert webhook._job_reason("something_new") is None
    assert webhook._job_reason(None) is None


async def test_admin_jobs_carry_and_show_reason(factory) -> None:
    await admin_seed(factory)
    await admin_run(factory, "destroy", "acme/api", "3")
    await admin_run(factory, "rebuild", "acme/web", "7")
    async with factory() as s:
        reasons = {j.kind: j.reason for j in (await s.execute(select(Job))).scalars()}
    assert reasons == {"destroy": "admin", "upsert": "admin"}
    _, out, _ = await admin_run(factory, "jobs")
    assert "REASON" in out.splitlines()[0] and "admin" in out
    _, out, _ = await admin_run(factory, "jobs", "--json")
    assert {j["reason"] for j in json.loads(out)} == {"admin"}

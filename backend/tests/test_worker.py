"""Durable job worker (plan C1, R17): claiming, per-PR serialization,
outcomes, retries with backoff, crash recovery and graceful stop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from queue_helpers import all_jobs, queue_db  # noqa: F401 - fixture
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import metrics
from app.config import get_settings
from app.models import Job
from app.services import jobs, worker

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def _fast_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EPHEMERAL_WORKER_POLL_INTERVAL", "0.02")
    monkeypatch.setenv("EPHEMERAL_MAX_CONCURRENT_BUILDS", "2")
    monkeypatch.setenv("EPHEMERAL_JOB_MAX_ATTEMPTS", "3")
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_worker() -> Iterator[None]:
    """Tests stop the worker themselves; this only drops leftover state
    from a failed test (its event loop is gone by teardown)."""
    yield
    worker._inflight.clear()
    worker._supervisor = worker._stopping = worker._wake = None


@pytest.fixture
def github() -> Any:
    service = MagicMock()
    service.create_preview = AsyncMock(return_value={"status": "created"})
    service.teardown_preview = AsyncMock(
        return_value={"status": "torn_down", "message": "removed"}
    )
    with (
        patch("app.routers.webhook.get_github_service", return_value=service),
        patch("app.services.worker.DockerService", MagicMock()),
    ):
        yield service


async def _enqueue(factory: Factory, **fields: Any) -> int:
    fields.setdefault("repository", "o/r")
    fields.setdefault("pr_number", 1)
    async with factory() as session:
        job = await jobs.enqueue(session, **fields)
        await session.commit()
        return job.id


async def _insert(factory: Factory, **fields: Any) -> int:
    """Insert a raw job row (bypassing enqueue's coalescing)."""
    data: dict[str, Any] = {
        "repository": "o/r",
        "pr_number": 1,
        "kind": "upsert",
        "status": "pending",
        "attempts": 0,
    }
    data.update(fields)
    async with factory() as session:
        job = Job(**data)
        session.add(job)
        await session.commit()
        return job.id


async def _job(factory: Factory, job_id: int) -> Job:
    async with factory() as session:
        job = await session.get(Job, job_id)
        assert job is not None
        return job


async def _until(predicate: Callable[[], Awaitable[bool]], timeout: float = 5) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not await predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


async def _statuses(factory: Factory) -> list[str]:
    return [job.status for job in await all_jobs(factory)]


def _count(kind: str, outcome: str) -> float:
    return metrics.JOBS.labels(kind=kind, outcome=outcome)._value.get()


def _spec(job: Job) -> worker.JobSpec:
    return worker.JobSpec(
        id=job.id,
        repository=job.repository,
        pr_number=job.pr_number,
        kind=job.kind,
        branch=job.branch,
        sha=job.sha,
        attempts=job.attempts,
    )


class TestHelpers:
    def test_backoff_schedule(self) -> None:
        assert [worker.backoff_for(n).total_seconds() for n in (0, 1, 2, 3, 9)] == [
            30, 30, 120, 600, 600,
        ]

    def test_safe_error_scrubs_tokens_and_truncates(self) -> None:
        exc = RuntimeError(
            "clone https://x-access-token:ghs_abcdefghijklmnop@github.com/o/r "
            "failed with ghp_ABCDEFGHIJKLMNOP\n" + "x" * 2000
        )
        text = worker.safe_error(exc)
        assert text.startswith("RuntimeError: ")
        assert "ghs_abcdefghijklmnop" not in text
        assert "ghp_ABCDEFGHIJKLMNOP" not in text
        assert "\n" not in text
        assert len(text) <= worker.LAST_ERROR_MAX_CHARS

    def test_as_utc_handles_naive_aware_and_none(self) -> None:
        naive = datetime(2026, 1, 1, 12, 0)
        assert worker._as_utc(naive).tzinfo is timezone.utc
        aware = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        assert worker._as_utc(aware) is aware
        assert worker._as_utc(None) < aware

    async def test_notify_and_stop_are_noops_when_not_running(self) -> None:
        worker.notify()
        assert not worker.is_running()
        await worker.stop()


class TestClaim:
    async def test_claims_oldest_first_up_to_limit(self, queue_db: Factory) -> None:
        a = await _enqueue(queue_db, pr_number=1, kind="upsert", sha="a")
        b = await _enqueue(queue_db, pr_number=2, kind="upsert", sha="b")
        c = await _enqueue(queue_db, pr_number=3, kind="destroy")
        claimed = await worker.claim_jobs(2, set())
        assert [spec.id for spec in claimed] == [a, b]
        assert (await _job(queue_db, a)).status == "running"
        assert (await _job(queue_db, c)).status == "pending"
        assert await worker.claim_jobs(0, set()) == []

    async def test_busy_key_is_skipped(self, queue_db: Factory) -> None:
        await _enqueue(queue_db, repository="O/R", pr_number=1, kind="upsert", sha="a")
        other = await _enqueue(queue_db, pr_number=2, kind="upsert", sha="b")
        claimed = await worker.claim_jobs(5, {worker.job_key("o/r", 1)})
        assert [spec.id for spec in claimed] == [other]

    async def test_oldest_job_of_a_key_gates_newer_ones(self, queue_db: Factory) -> None:
        """A destroy waiting on its retry backoff must not be overtaken by
        a newer upsert for the same PR (it would tear the fresh preview
        down afterwards)."""
        later = datetime.now(timezone.utc) + timedelta(minutes=5)
        await _insert(queue_db, kind="destroy", run_after=later)
        await _insert(queue_db, kind="upsert", sha="b")
        assert await worker.claim_jobs(5, set()) == []

    async def test_claim_is_atomic(self, queue_db: Factory) -> None:
        job_id = await _enqueue(queue_db, kind="upsert", sha="a")
        first, second = await asyncio.gather(
            worker.claim_jobs(1, set()), worker.claim_jobs(1, set())
        )
        assert [spec.id for spec in first + second] == [job_id]


class TestOutcomes:
    @pytest.mark.parametrize(
        ("result", "status", "outcome"),
        [
            ("created", "done", "done"),
            ("superseded", "superseded", "superseded"),
            ("failed", "done", "failed"),
        ],
    )
    async def test_upsert_result_mapping(
        self, queue_db: Factory, github: Any, result: str, status: str, outcome: str
    ) -> None:
        github.create_preview.return_value = {"status": result}
        job_id = await _enqueue(
            queue_db, kind="upsert", branch="feat", sha="abc", delivery_id="d1"
        )
        before = _count("upsert", outcome)
        [spec] = await worker.claim_jobs(1, set())
        assert await worker.execute_job(spec) == outcome

        job = await _job(queue_db, job_id)
        assert (job.status, job.attempts) == (status, 0)
        assert _count("upsert", outcome) == before + 1
        args = github.create_preview.call_args
        assert args.args == ("o", "r", 1, "feat", "abc")
        assert "docker_service" in args.kwargs

    async def test_destroy_runs_teardown(self, queue_db: Factory, github: Any) -> None:
        job_id = await _enqueue(queue_db, pr_number=4, kind="destroy")
        [spec] = await worker.claim_jobs(1, set())
        assert await worker.execute_job(spec) == "done"
        github.teardown_preview.assert_awaited_once()
        assert github.teardown_preview.call_args.args == ("o", "r", 4)
        assert (await _job(queue_db, job_id)).status == "done"

    async def test_failed_teardown_is_not_retried(
        self, queue_db: Factory, github: Any
    ) -> None:
        github.teardown_preview.return_value = {"status": "failed"}
        job_id = await _enqueue(queue_db, kind="destroy")
        [spec] = await worker.claim_jobs(1, set())
        assert await worker.execute_job(spec) == "failed"
        assert (await _job(queue_db, job_id)).status == "done"

    async def test_upsert_with_newer_job_is_superseded(
        self, queue_db: Factory, github: Any
    ) -> None:
        old = await _enqueue(queue_db, kind="upsert", sha="a")
        [spec] = await worker.claim_jobs(1, set())
        # Arrives after the claim (enqueue no longer touches running rows).
        await _enqueue(queue_db, repository="O/R", kind="upsert", sha="b")
        assert await worker.execute_job(spec) == "superseded"
        github.create_preview.assert_not_awaited()
        assert (await _job(queue_db, old)).status == "superseded"

    async def test_job_for_other_pr_does_not_supersede(
        self, queue_db: Factory, github: Any
    ) -> None:
        await _enqueue(queue_db, kind="upsert", sha="a")
        [spec] = await worker.claim_jobs(1, set())
        await _enqueue(queue_db, pr_number=2, kind="upsert", sha="b")
        assert await worker.execute_job(spec) == "done"


class TestRetries:
    async def test_exception_retries_with_backoff_then_dead(
        self, queue_db: Factory, github: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        github.create_preview.side_effect = RuntimeError(
            "daemon gone token=ghs_supersecrettoken123"
        )
        job_id = await _enqueue(queue_db, kind="upsert", sha="a")
        dead_before = _count("upsert", "dead")

        for attempt, delay in ((1, 30), (2, 120)):
            [spec] = await worker.claim_jobs(1, set()) or [
                _spec(await _job(queue_db, job_id))
            ]
            started = datetime.now(timezone.utc)
            assert await worker.execute_job(spec) == "retry"
            job = await _job(queue_db, job_id)
            assert (job.status, job.attempts) == ("pending", attempt)
            assert "ghs_supersecrettoken123" not in (job.last_error or "")
            assert "RuntimeError" in (job.last_error or "")
            run_after = worker._as_utc(job.run_after)
            assert started + timedelta(seconds=delay - 1) <= run_after
            assert run_after <= started + timedelta(seconds=delay + 5)
            # Backoff holds it back from the next poll.
            assert await worker.claim_jobs(1, set()) == []

        with caplog.at_level(logging.ERROR, logger="app.services.worker"):
            spec = _spec(await _job(queue_db, job_id))
            assert await worker.execute_job(spec) == "dead"
        job = await _job(queue_db, job_id)
        assert (job.status, job.attempts) == ("dead", 3)
        assert _count("upsert", "dead") == dead_before + 1
        assert any("dead" in r.getMessage() for r in caplog.records)


class TestLoop:
    async def test_start_recovers_running_jobs(
        self, queue_db: Factory, github: Any
    ) -> None:
        job_id = await _insert(queue_db, status="running", attempts=1, sha="a")
        with patch.object(worker, "poll_once", AsyncMock(return_value=0)):
            await worker.start()
            job = await _job(queue_db, job_id)
            assert (job.status, job.attempts) == ("pending", 1)
            await worker.stop(timeout=1)

    async def test_start_survives_recovery_failure(
        self, queue_db: Factory, caplog: pytest.LogCaptureFixture
    ) -> None:
        with (
            patch.object(
                worker, "recover_running_jobs", AsyncMock(side_effect=OSError("db"))
            ),
            patch.object(worker, "poll_once", AsyncMock(return_value=0)),
        ):
            await worker.start()
            assert worker.is_running()
            await worker.start()  # idempotent while running
            await worker.stop(timeout=1)
        assert any("recovery failed" in r.getMessage() for r in caplog.records)

    async def test_worker_processes_enqueued_jobs(
        self, queue_db: Factory, github: Any
    ) -> None:
        await worker.start()
        await _enqueue(queue_db, kind="upsert", sha="a")
        await _enqueue(queue_db, pr_number=2, kind="destroy")
        worker.notify()
        await _until(lambda: _all_terminal(queue_db))
        assert await _statuses(queue_db) == ["done", "done"]
        github.create_preview.assert_awaited_once()
        github.teardown_preview.assert_awaited_once()
        await worker.stop(timeout=1)

    async def test_concurrency_is_bounded(
        self, queue_db: Factory, github: Any
    ) -> None:
        active = 0
        peak = 0

        async def slow(*args: Any, **kwargs: Any) -> dict[str, str]:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            return {"status": "created"}

        github.create_preview.side_effect = slow
        for pr in range(1, 6):
            await _enqueue(queue_db, pr_number=pr, kind="upsert", sha=f"s{pr}")
        await worker.start()
        await _until(lambda: _all_terminal(queue_db))
        await worker.stop(timeout=1)
        assert github.create_preview.await_count == 5
        assert peak == 2

    async def test_poll_failure_is_logged_and_loop_continues(
        self, queue_db: Factory, github: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        real = worker.claim_jobs
        calls = {"n": 0}

        async def flaky(limit: int, busy: set[tuple[str, int]]) -> list[Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("db blip")
            return await real(limit, busy)

        await _enqueue(queue_db, kind="upsert", sha="a")
        with patch.object(worker, "claim_jobs", side_effect=flaky):
            await worker.start()
            await _until(lambda: _all_terminal(queue_db))
            await worker.stop(timeout=1)
        assert any("poll failed" in r.getMessage() for r in caplog.records)

    async def test_bookkeeping_crash_is_logged(
        self, queue_db: Factory, github: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        job_id = await _enqueue(queue_db, kind="upsert", sha="a")
        with (
            caplog.at_level(logging.ERROR, logger="app.services.worker"),
            patch.object(worker, "_set_status", AsyncMock(side_effect=OSError("db"))),
        ):
            await worker.start()
            await _until(lambda: _created_once(github))
            await asyncio.sleep(0.05)
            await worker.stop(timeout=1)
        assert any("crashed" in r.getMessage() for r in caplog.records)
        # Left running: crash recovery on the next start() requeues it.
        assert (await _job(queue_db, job_id)).status == "running"

    async def test_stop_requeues_interrupted_jobs(
        self, queue_db: Factory, github: Any
    ) -> None:
        github.create_preview.side_effect = _hang
        job_id = await _enqueue(queue_db, kind="upsert", sha="a")
        await worker.start()
        await _until(lambda: _created_once(github))
        await worker.stop(timeout=0.05)
        assert not worker.is_running()
        job = await _job(queue_db, job_id)
        assert (job.status, job.attempts) == ("pending", 0)

    async def test_stop_waits_for_in_flight_jobs(
        self, queue_db: Factory, github: Any
    ) -> None:
        async def short(*args: Any, **kwargs: Any) -> dict[str, str]:
            await asyncio.sleep(0.05)
            return {"status": "created"}

        github.create_preview.side_effect = short
        job_id = await _enqueue(queue_db, kind="upsert", sha="a")
        await worker.start()
        await _until(lambda: _created_once(github))
        await worker.stop(timeout=5)
        assert (await _job(queue_db, job_id)).status == "done"

    async def test_stop_cancels_a_stuck_supervisor(self, queue_db: Factory) -> None:
        async def hang(*args: Any) -> list[Any]:
            await asyncio.Event().wait()
            return []

        with (
            patch.object(worker, "claim_jobs", side_effect=hang),
            patch.object(worker, "_SUPERVISOR_STOP_GRACE_SECONDS", 0.05),
        ):
            await worker.start()
            await asyncio.sleep(0.02)
            await worker.stop(timeout=1)
        assert not worker.is_running()

    async def test_requeue_failure_is_logged(
        self, queue_db: Factory, github: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        github.create_preview.side_effect = _hang
        await _enqueue(queue_db, kind="upsert", sha="a")
        await worker.start()
        await _until(lambda: _created_once(github))
        with patch.object(worker, "_requeue", AsyncMock(side_effect=OSError("db"))):
            await worker.stop(timeout=0.05)
        assert any("requeue" in r.getMessage() for r in caplog.records)


class TestOrdering:
    """Plan §1.4 coalescing guarantees, end to end through the loop."""

    async def test_two_upserts_then_destroy_only_destroy_runs(
        self, queue_db: Factory, github: Any
    ) -> None:
        await _enqueue(queue_db, kind="upsert", sha="a")
        await _enqueue(queue_db, kind="upsert", sha="b")
        await _enqueue(queue_db, kind="destroy")
        await worker.start()
        await _until(lambda: _all_terminal(queue_db))
        github.create_preview.assert_not_awaited()
        github.teardown_preview.assert_awaited_once()
        await worker.stop(timeout=1)
        assert await _statuses(queue_db) == ["superseded", "superseded", "done"]

    async def test_running_upsert_finishes_before_next_one_starts(
        self, queue_db: Factory, github: Any
    ) -> None:
        order: list[str] = []
        release = asyncio.Event()

        async def build(owner: str, repo: str, pr: int, branch: str, sha: str,
                        **kwargs: Any) -> dict[str, str]:
            order.append(f"start:{sha}")
            if sha == "a":
                await release.wait()
            order.append(f"end:{sha}")
            return {"status": "created"}

        github.create_preview.side_effect = build
        await _enqueue(queue_db, kind="upsert", sha="a")
        await worker.start()
        await _until(lambda: _started(order, "a"))

        await _enqueue(queue_db, kind="upsert", sha="b")
        worker.notify()
        # Several polls pass while "a" holds the PR: "b" must wait.
        await asyncio.sleep(0.15)
        assert order == ["start:a"]

        release.set()
        await _until(lambda: _all_terminal(queue_db))
        await worker.stop(timeout=1)
        assert order == ["start:a", "end:a", "start:b", "end:b"]
        assert await _statuses(queue_db) == ["done", "done"]


async def _hang(*args: Any, **kwargs: Any) -> dict[str, str]:
    await asyncio.Event().wait()
    return {"status": "created"}


async def _all_terminal(factory: Factory) -> bool:
    statuses = await _statuses(factory)
    return bool(statuses) and all(s not in ("pending", "running") for s in statuses)


async def _created_once(github: Any) -> bool:
    return github.create_preview.await_count >= 1


async def _started(order: list[str], sha: str) -> bool:
    return f"start:{sha}" in order

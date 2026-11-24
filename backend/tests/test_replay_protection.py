"""Tests for X-GitHub-Delivery replay protection.

Delivery IDs are recorded durably in the ``deliveries`` table (survives
restarts; 24 h TTL pruned by ``jobs.prune_deliveries``); duplicates are
rejected with 409. A missing header is accepted (GitHub always sends
it) with a warning.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from queue_helpers import delivery_ids, queue_db, signed_headers  # noqa: F401
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.routers.webhook import record_delivery, router

Factory = async_sessionmaker[AsyncSession]

PAYLOAD = (
    b'{"action": "opened", "pull_request": {"number": 1, "head": '
    b'{"ref": "main", "sha": "abc"}}, "repository": {"full_name": "o/r"}}'
)


class TestRecordDelivery:
    async def test_first_delivery_accepted_duplicate_rejected(
        self, queue_db: Factory, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with queue_db() as session:
            assert await record_delivery(session, "uuid-1", "o/r") is True
            await session.commit()
        with caplog.at_level("WARNING", logger="app.routers.webhook"):
            async with queue_db() as session:
                assert await record_delivery(session, "uuid-1", "o/r") is False
        assert any("possible replay" in r.getMessage() for r in caplog.records)

    async def test_ids_are_global_not_per_repo(self, queue_db: Factory) -> None:
        """GitHub delivery IDs are GUIDs: a reused ID is a replay whatever
        repository the (attacker-chosen) payload names."""
        async with queue_db() as session:
            assert await record_delivery(session, "uuid-1", "o/r") is True
            await session.commit()
        async with queue_db() as session:
            assert await record_delivery(session, "uuid-1", "other/repo") is False

    async def test_uncommitted_delivery_is_not_remembered(
        self, queue_db: Factory
    ) -> None:
        async with queue_db() as session:
            assert await record_delivery(session, "uuid-2", "o/r") is True
            await session.rollback()
        assert await delivery_ids(queue_db) == []


class TestReplayAtEndpoint:
    def _client(self) -> TestClient:
        app = FastAPI()
        app.include_router(router)
        return TestClient(app)

    def test_replayed_delivery_gets_409(self, queue_db: Factory) -> None:
        client = self._client()
        with patch(
            "app.routers.webhook.handle_pull_request",
            new_callable=AsyncMock,
            return_value={"status": "queued", "message": "ok"},
        ):
            headers = signed_headers("pull_request", PAYLOAD, "same-delivery-id")
            first = client.post("/webhook", content=PAYLOAD, headers=headers)
            assert first.status_code == 202

            replay = client.post("/webhook", content=PAYLOAD, headers=headers)
            assert replay.status_code == 409

    def test_missing_delivery_header_accepted_with_warning(
        self, queue_db: Factory, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = self._client()
        with caplog.at_level("WARNING", logger="app.routers.webhook"):
            response = client.post(
                "/webhook",
                content=PAYLOAD,
                headers=signed_headers("pull_request", PAYLOAD),
            )
            again = client.post(
                "/webhook",
                content=PAYLOAD,
                headers=signed_headers("pull_request", PAYLOAD),
            )
        assert (response.status_code, again.status_code) == (202, 202)
        assert any(
            "X-GitHub-Delivery" in record.message for record in caplog.records
        )

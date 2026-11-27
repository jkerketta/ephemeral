"""Tests for webhook replay protection (M2).

Delivery IDs and the SHA-256 of each verified body are recorded durably
in the ``deliveries`` table (survives restarts; 24 h TTL); a repeated ID
or a repeated body is rejected with 409. The ID header is not covered by
the HMAC, so the body hash is what stops a captured delivery replayed
under a fresh ID. A missing or blank X-GitHub-Delivery header is a 400.
"""

from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from queue_helpers import delivery_ids, queue_db, signed_headers  # noqa: F401
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Delivery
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

    async def test_same_body_under_a_new_id_is_rejected(
        self, queue_db: Factory
    ) -> None:
        async with queue_db() as session:
            assert await record_delivery(session, "a", "o/r", "f" * 64) is True
            await session.commit()
        async with queue_db() as session:
            assert await record_delivery(session, "b", "o/r", "f" * 64) is False
        assert await delivery_ids(queue_db) == ["a"]

    async def test_legacy_rows_without_a_hash_never_collide(
        self, queue_db: Factory
    ) -> None:
        async with queue_db() as session:
            assert await record_delivery(session, "old-1", "o/r") is True
            assert await record_delivery(session, "old-2", "o/r") is True
            assert await record_delivery(session, "new", "o/r", "e" * 64) is True
            await session.commit()
        assert sorted(await delivery_ids(queue_db)) == ["new", "old-1", "old-2"]


class TestReplayAtEndpoint:
    def _client(self) -> TestClient:
        app = FastAPI()
        app.include_router(router)
        return TestClient(app)

    def _post(self, client: TestClient, body: bytes, delivery: str):  # type: ignore[no-untyped-def]
        with patch(
            "app.routers.webhook.handle_pull_request",
            new_callable=AsyncMock,
            return_value={"status": "queued", "message": "ok"},
        ) as handler:
            response = client.post(
                "/webhook",
                content=body,
                headers=signed_headers("pull_request", body, delivery),
            )
        return response, handler

    def test_replayed_delivery_gets_409(self, queue_db: Factory) -> None:
        client = self._client()
        assert self._post(client, PAYLOAD, "same-delivery-id")[0].status_code == 202
        assert self._post(client, PAYLOAD, "same-delivery-id")[0].status_code == 409

    def test_replayed_body_with_a_new_delivery_id_gets_409(
        self, queue_db: Factory, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = self._client()
        first, _ = self._post(client, PAYLOAD, "delivery-1")
        assert first.status_code == 202
        with caplog.at_level("WARNING", logger="app.routers.webhook"):
            replay, handler = self._post(client, PAYLOAD, "delivery-2")
        assert replay.status_code == 409
        assert replay.json()["detail"] == "Duplicate delivery rejected"
        handler.assert_not_awaited()
        assert any("possible replay" in r.getMessage() for r in caplog.records)

    def test_a_different_body_is_accepted(self, queue_db: Factory) -> None:
        client = self._client()
        assert self._post(client, PAYLOAD, "d-1")[0].status_code == 202
        other = PAYLOAD.replace(b'"number": 1', b'"number": 2')
        assert self._post(client, other, "d-2")[0].status_code == 202

    async def test_body_hash_is_stored(self, queue_db: Factory) -> None:
        client = self._client()
        assert self._post(client, PAYLOAD, "d-hash")[0].status_code == 202
        async with queue_db() as session:
            row = (await session.execute(select(Delivery))).scalar_one()
        assert row.delivery_id == "d-hash"
        assert row.body_sha256 == hashlib.sha256(PAYLOAD).hexdigest()

    @pytest.mark.parametrize("delivery", ["", "   "])
    async def test_missing_or_blank_delivery_header_gets_400(
        self, queue_db: Factory, delivery: str
    ) -> None:
        client = self._client()
        headers = signed_headers("pull_request", PAYLOAD, "")
        if delivery:
            headers["X-GitHub-Delivery"] = delivery
        with patch(
            "app.routers.webhook.handle_pull_request", new_callable=AsyncMock
        ) as handler:
            response = client.post("/webhook", content=PAYLOAD, headers=headers)
        assert response.status_code == 400
        assert "X-GitHub-Delivery" in response.json()["detail"]
        handler.assert_not_awaited()
        assert await delivery_ids(queue_db) == []

    async def test_oversized_delivery_id_gets_400(self, queue_db: Factory) -> None:
        client = self._client()
        response, handler = self._post(client, PAYLOAD, "x" * 65)
        assert response.status_code == 400
        handler.assert_not_awaited()
        assert await delivery_ids(queue_db) == []

    def test_bad_signature_is_401_before_the_header_check(
        self, queue_db: Factory
    ) -> None:
        client = self._client()
        headers = signed_headers("pull_request", PAYLOAD, "")
        headers["X-Hub-Signature-256"] = "sha256=" + "0" * 64
        response = client.post("/webhook", content=PAYLOAD, headers=headers)
        assert response.status_code == 401

"""Tests for X-GitHub-Delivery replay protection.

Recent delivery IDs are remembered per repo in a bounded LRU (cap 1000,
24h TTL); duplicates are rejected with 409. A missing header is accepted
(GitHub always sends it) with a warning.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from app.routers.webhook import (
    _DELIVERY_CAP,
    _seen_deliveries,
    register_delivery,
    reset_delivery_cache,
)


@pytest.fixture(autouse=True)
def _clean_delivery_cache() -> None:
    reset_delivery_cache()
    yield
    reset_delivery_cache()


class TestRegisterDelivery:
    @pytest.mark.asyncio
    async def test_first_delivery_accepted_duplicate_rejected(self) -> None:
        assert await register_delivery("o/r", "uuid-1") is True
        assert await register_delivery("o/r", "uuid-1") is False

    @pytest.mark.asyncio
    async def test_same_id_for_different_repo_is_not_a_replay(self) -> None:
        assert await register_delivery("o/r", "uuid-1") is True
        assert await register_delivery("other/repo", "uuid-1") is True

    @pytest.mark.asyncio
    async def test_missing_header_is_accepted(self) -> None:
        assert await register_delivery("o/r", "") is True
        assert await register_delivery("o/r", "") is True

    @pytest.mark.asyncio
    async def test_entries_older_than_ttl_are_pruned(self) -> None:
        assert await register_delivery("o/r", "old-1") is True

        with patch("app.routers.webhook.time") as mock_time:
            mock_time.time.return_value = time.time() + 25 * 3600
            # Entry expired: the same ID is acceptable again.
            assert await register_delivery("o/r", "old-1") is True

    @pytest.mark.asyncio
    async def test_lru_cap_evicts_oldest_entry(self) -> None:
        for i in range(_DELIVERY_CAP):
            await register_delivery(f"repo-{i}", f"uuid-{i}")
        assert len(_seen_deliveries) == _DELIVERY_CAP

        # One more pushes out the oldest entry.
        await register_delivery("fresh", "fresh-id")
        assert len(_seen_deliveries) <= _DELIVERY_CAP
        # The oldest delivery's memory was evicted: accepted again.
        assert await register_delivery("repo-0", "uuid-0") is True
        # Recent entries are still remembered.
        assert (
            await register_delivery(
                f"repo-{_DELIVERY_CAP - 1}", f"uuid-{_DELIVERY_CAP - 1}"
            )
            is False
        )

    @pytest.mark.asyncio
    async def test_recent_duplicate_refreshes_recency(self) -> None:
        """A duplicate attempt must not evict fresh state nor extend TTL."""
        await register_delivery("o/r", "dup")

        with patch("app.routers.webhook.time") as mock_time:
            mock_time.time.return_value = time.time() + 23 * 3600
            assert await register_delivery("o/r", "dup") is False
            mock_time.time.return_value = time.time() + 47 * 3600
            # The TTL anchored at first sight: long past by now.
            assert await register_delivery("o/r", "dup") is True


class TestReplayAtEndpoint:
    def _client(self) -> object:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.routers.webhook import router

        app = FastAPI()
        app.include_router(router)
        return TestClient(app)

    def _post(self, client: object, payload: bytes, delivery: str):
        import hashlib
        import hmac as hmac_mod

        sig = hmac_mod.new(
            b"test-secret-for-hmac", payload, hashlib.sha256
        ).hexdigest()
        headers = {
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": f"sha256={sig}",
            "X-GitHub-Delivery": delivery,
            "Content-Type": "application/json",
        }
        return client.post("/webhook", content=payload, headers=headers)

    def test_replayed_delivery_gets_409(self) -> None:
        client = self._client()
        with (
            patch(
                "app.routers.webhook.handle_pull_request"
            ) as mock_handler,
        ):
            mock_handler.return_value = MagicMock()
            payload = b'{"action": "opened", "pull_request": {"number": 1, "head": {"ref": "main", "sha": "abc"}}, "repository": {"full_name": "o/r"}}'

            first = self._post(client, payload, "same-delivery-id")
            assert first.status_code == 202

            replay = self._post(client, payload, "same-delivery-id")
            assert replay.status_code == 409

    def test_missing_delivery_header_accepted_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import hashlib
        import hmac as hmac_mod

        client = self._client()
        payload = b'{"action": "opened", "pull_request": {"number": 1, "head": {"ref": "main", "sha": "abc"}}, "repository": {"full_name": "o/r"}}'
        sig = hmac_mod.new(
            b"test-secret-for-hmac", payload, hashlib.sha256
        ).hexdigest()

        with caplog.at_level("WARNING", logger="app.routers.webhook"):
            response = client.post(
                "/webhook",
                content=payload,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-Hub-Signature-256": f"sha256={sig}",
                    "Content-Type": "application/json",
                },
            )
        assert response.status_code == 202
        assert any(
            "X-GitHub-Delivery" in record.message
            for record in caplog.records
        )

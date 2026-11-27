"""Tests for the webhook body size cap (1 MB, enforced pre-buffering).

Unauthenticated floods must be rejected with 413 before the body is
buffered: Content-Length is checked up front, and streamed bodies are
aborted as soon as the cap is exceeded.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from queue_helpers import queue_db  # noqa: F401 - fixture

from app.routers.webhook import MAX_WEBHOOK_BODY_BYTES, router

SECRET = b"test-secret-for-hmac"


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _signed_headers(payload: bytes) -> dict[str, str]:
    sig = hmac.new(SECRET, payload, hashlib.sha256).hexdigest()
    return {
        "X-GitHub-Event": "pull_request",
        "X-Hub-Signature-256": f"sha256={sig}",
        "X-GitHub-Delivery": str(uuid.uuid4()),
        "Content-Type": "application/json",
    }


VALID_PAYLOAD = (
    b'{"action": "opened", "pull_request": {"number": 1, "head": '
    b'{"ref": "main", "sha": "abc"}}, "repository": {"full_name": "o/r"}}'
)


class TestContentSizeCap:
    @pytest.mark.asyncio
    async def test_oversized_content_length_returns_413(self) -> None:
        transport = ASGITransport(app=FastAPI())
        # Build a real oversized body so httpx sets its true length.
        big_payload = VALID_PAYLOAD + b" " * (MAX_WEBHOOK_BODY_BYTES + 1)
        app = FastAPI()
        app.include_router(router)
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.post(
                "/webhook",
                content=big_payload,
                headers=_signed_headers(big_payload),
            )
        assert response.status_code == 413

    @pytest.mark.asyncio
    async def test_streamed_oversized_body_aborts_before_full_read(
        self,
    ) -> None:
        """A chunked flood (no Content-Length) must be cut off after the
        cap — the producer must NOT be drained completely."""
        pulls = {"n": 0}
        chunk = b"x" * (256 * 1024)

        async def flood() -> AsyncIterator[bytes]:
            for _ in range(16):  # 4 MB total
                pulls["n"] += 1
                yield chunk

        app = FastAPI()
        app.include_router(router)
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.post(
                "/webhook",
                content=flood(),
                headers={
                    "X-GitHub-Event": "pull_request",
                    # Signature over garbage: irrelevant, size fires first.
                    "X-Hub-Signature-256": "sha256=" + "0" * 64,
                    "Content-Type": "application/json",
                },
            )

        assert response.status_code == 413
        # 1 MB cap / 256 KB chunks = 5 would suffice; far fewer than 16.
        assert pulls["n"] <= 6

    @pytest.mark.asyncio
    async def test_valid_body_still_processed(self, queue_db) -> None:  # type: ignore[no-untyped-def]
        from unittest.mock import AsyncMock, patch

        app = FastAPI()
        app.include_router(router)
        transport = ASGITransport(app=app)
        with patch(
            "app.routers.webhook.handle_pull_request",
            new_callable=AsyncMock,
            return_value={"status": "created", "message": "ok"},
        ):
            async with AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                response = await client.post(
                    "/webhook",
                    content=VALID_PAYLOAD,
                    headers=_signed_headers(VALID_PAYLOAD),
                )
        assert response.status_code == 202

    def test_content_length_header_over_limit_without_body(
        self, client: TestClient
    ) -> None:
        """A lying-large Content-Length with a small body is still 413."""
        response = client.post(
            "/webhook",
            content=b"{}",
            headers={
                **_signed_headers(b"{}"),
                "Content-Length": str(MAX_WEBHOOK_BODY_BYTES + 10),
            },
        )
        assert response.status_code == 413

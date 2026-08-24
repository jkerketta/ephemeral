"""GitHub webhook receiver endpoint.

GitHub marks a delivery as failed unless the server responds within 10
seconds, so heavy pull_request processing (clone + build + start, often
minutes) is handed off to a tracked background task and acknowledged
with 202 immediately after signature verification.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
from collections import OrderedDict
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from app.database import async_session
from app.readiness import is_configured
from app.schemas import WebhookEvent, WebhookResponse
from app.services.docker import DockerService
from app.services.github import GitHubService, WebhookVerificationError

logger = logging.getLogger(__name__)

router = APIRouter()

_github_service: GitHubService | None = None

# Background tasks for in-flight PR event processing. Holding strong
# references keeps them from being garbage-collected mid-build.
_background_tasks: set[asyncio.Task[None]] = set()

# Replay protection: recently seen X-GitHub-Delivery IDs per repo.
# Bounded FIFO cache — oldest *registered* entry is evicted past the
# cap; duplicates never re-insert, so recency never needs refreshing.
# IDs are registered when accepted (before processing completes): a
# crash mid-build means an operator redelivery of that ID gets 409 —
# the standard replay-cache trade-off.
_DELIVERY_CAP = 1000
_DELIVERY_TTL_SECONDS = 24 * 3600
_seen_deliveries: "OrderedDict[tuple[str | None, str], float]" = OrderedDict()
_delivery_guard = asyncio.Lock()

# Unauthenticated memory-DoS guard: reject bodies over 1 MB before they
# are buffered (GitHub payloads are far smaller).
MAX_WEBHOOK_BODY_BYTES = 1024 * 1024


async def _read_body_capped(request: Request) -> bytes | None:
    """Read the request body enforcing ``MAX_WEBHOOK_BODY_BYTES``.

    Returns ``None`` when the body is too large, rejecting it before it
    is fully buffered: an oversized Content-Length short-circuits the
    read entirely and streamed bodies abort mid-stream past the cap.
    """
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_WEBHOOK_BODY_BYTES:
                return None
        except ValueError:
            logger.warning("Malformed Content-Length %r", content_length)

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_WEBHOOK_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def reset_delivery_cache() -> None:
    """Clear replay-protection state (used by tests)."""
    _seen_deliveries.clear()


async def register_delivery(repo: str | None, delivery_id: str) -> bool:
    """Record a delivery ID; return False when it was already seen.

    Entries older than ``_DELIVERY_TTL_SECONDS`` are pruned and the map
    is capped at ``_DELIVERY_CAP`` entries (LRU eviction). A missing
    header is always accepted by the caller — GitHub always sends it.
    """
    if not delivery_id:
        return True

    now = time.time()
    key = (repo, delivery_id)
    async with _delivery_guard:
        # Prune expired entries first. Entries are inserted in arrival
        # order, so the scan stops at the first fresh entry; a rare
        # interleaving can leave one expired entry behind its neighbours,
        # which only *tightens* retention (safe direction).
        for cached_key, seen_at in list(_seen_deliveries.items()):
            if now - seen_at > _DELIVERY_TTL_SECONDS:
                del _seen_deliveries[cached_key]
            else:
                break  # OrderedDict is insertion-ordered by first sight

        if key in _seen_deliveries:
            logger.warning(
                "Duplicate webhook delivery '%s' for repo=%s rejected "
                "(possible replay)",
                delivery_id,
                repo,
            )
            return False

        _seen_deliveries[key] = now
        while len(_seen_deliveries) > _DELIVERY_CAP:
            _seen_deliveries.popitem(last=False)
    return True


def _on_background_done(
    task: asyncio.Task[None],
    *,
    repository_full_name: str | None,
    pr_number: int | None,
) -> None:
    """Discard a finished background task and log any failure."""
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "Background webhook processing failed for repo=%s pr=%s",
            repository_full_name,
            pr_number,
            exc_info=exc,
        )


def _spawn_pr_processing(event: WebhookEvent) -> None:
    """Process a PR event in a tracked background task.

    The per-(repo, pr) lock and idempotency checks live inside the
    pipeline itself, so serialization semantics are preserved here.
    """
    task = asyncio.create_task(handle_pull_request(event))
    _background_tasks.add(task)
    task.add_done_callback(
        functools.partial(
            _on_background_done,
            repository_full_name=event.repository_full_name,
            pr_number=event.pr_number,
        )
    )


def get_github_service() -> GitHubService:
    """Get or create a GitHub service instance."""
    global _github_service  # noqa: PLW0603
    if _github_service is None:
        _github_service = GitHubService()
    return _github_service


def parse_webhook_event(
    event_type: str, payload: dict[str, Any]
) -> WebhookEvent:
    """Parse a GitHub webhook payload into a structured event."""
    action = payload.get("action")
    repo = payload.get("repository", {})
    repo_full_name = repo.get("full_name")
    installation = payload.get("installation", {})
    installation_id = installation.get("id")

    pr_number: int | None = None
    branch: str | None = None
    commit_sha: str | None = None

    if event_type == "pull_request":
        pr_data = payload.get("pull_request", {})
        pr_number = pr_data.get("number")
        branch = pr_data.get("head", {}).get("ref")
        commit_sha = pr_data.get("head", {}).get("sha")

    return WebhookEvent(
        event_type=event_type,
        action=action,
        repository_full_name=repo_full_name,
        pr_number=pr_number,
        branch=branch,
        commit_sha=commit_sha,
        installation_id=installation_id,
    )


async def handle_pull_request(event: WebhookEvent) -> dict[str, str]:
    """Handle pull_request webhook events.

    Capacity note: each accepted delivery holds one DB session for the
    duration of its build (the session is created here and handed to
    DockerService). Builds serialize through the 2-worker docker
    executor, but sessions are held while waiting, so very large
    simultaneous bursts of *distinct* PRs can approach the SQLAlchemy
    pool limit — a documented capacity bound, not a leak.
    """
    logger.info(
        "PR event: action=%s repo=%s pr=%s",
        event.action,
        event.repository_full_name,
        event.pr_number,
    )
    if not event.repository_full_name or not event.pr_number:
        return {"status": "ignored", "message": "Missing required PR data"}

    owner, repo = event.repository_full_name.split("/", 1)
    service = get_github_service()

    async with async_session() as db:
        docker_service = DockerService(db_session=db)

        if event.action == "opened":
            result = await service.create_preview(
                owner,
                repo,
                event.pr_number,
                event.branch or "",
                event.commit_sha or "",
                docker_service=docker_service,
            )
            await db.commit()
            return {"status": result["status"], "message": f"Preview {result['status']}"}

        if event.action == "synchronize":
            await service.teardown_preview(
                owner, repo, event.pr_number, docker_service=docker_service
            )
            result = await service.create_preview(
                owner,
                repo,
                event.pr_number,
                event.branch or "",
                event.commit_sha or "",
                docker_service=docker_service,
            )
            await db.commit()
            return {"status": result["status"], "message": f"Preview {result['status']}"}

        if event.action == "closed":
            result = await service.teardown_preview(
                owner, repo, event.pr_number, docker_service=docker_service
            )
            await db.commit()
            return {"status": result["status"], "message": result["message"]}

    return {"status": "ignored", "message": f"Unhandled PR action: {event.action}"}


async def handle_installation(event: WebhookEvent) -> dict[str, str]:
    """Handle installation webhook events."""
    logger.info(
        "Installation event: action=%s installation_id=%s",
        event.action,
        event.installation_id,
    )
    if event.action == "created":
        return {"status": "processed", "message": "Installation registered"}
    if event.action == "deleted":
        return {"status": "processed", "message": "Installation removed"}
    return {
        "status": "ignored",
        "message": f"Unhandled installation action: {event.action}",
    }


@router.post("/webhook", response_model=WebhookResponse)
async def receive_webhook(
    request: Request,
    x_github_event: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
    x_github_delivery: str | None = Header(default=None),
) -> JSONResponse:
    """Accept and validate GitHub webhook payloads.

    Verifies HMAC-SHA256 signature, parses the event, and routes
    to the appropriate handler.
    """
    if not is_configured():
        raise HTTPException(
            status_code=503,
            detail="Webhook processing not configured: "
            "GITHUB_APP_ID, GITHUB_WEBHOOK_SECRET and the app private "
            "key must be set (see server logs)",
        )

    raw_body = await _read_body_capped(request)
    if raw_body is None:
        raise HTTPException(
            status_code=413,
            detail="Payload too large",
        )

    service = get_github_service()
    try:
        service.validate_webhook_signature(raw_body, x_hub_signature_256 or "")
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    event_type = x_github_event or "unknown"
    try:
        # Parse the exact bytes that were HMAC-verified above (the body
        # was size-capped before buffering, so it is safe to hold).
        payload: dict[str, Any] = json.loads(raw_body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event = parse_webhook_event(event_type, payload)

    # Replay protection: reject delivery IDs already processed for this
    # repo. A missing header is accepted (GitHub always sends it).
    if x_github_delivery:
        if not await register_delivery(
            event.repository_full_name, x_github_delivery
        ):
            raise HTTPException(
                status_code=409,
                detail="Duplicate delivery rejected",
            )
    else:
        logger.warning(
            "Missing X-GitHub-Delivery header; accepting without "
            "replay protection"
        )

    if event_type == "pull_request":
        _spawn_pr_processing(event)
        return JSONResponse(
            status_code=202,
            content=WebhookResponse(
                status="accepted",
                event_type=event_type,
                message="Event accepted for background processing",
            ).model_dump(),
        )

    if event_type == "installation":
        handler_result = await handle_installation(event)
    else:
        handler_result = {
            "status": "ignored",
            "message": f"Unhandled event type: {event_type}",
        }

    return JSONResponse(
        content=WebhookResponse(
            status=handler_result["status"],
            event_type=event_type,
            message=handler_result["message"],
        ).model_dump()
    )

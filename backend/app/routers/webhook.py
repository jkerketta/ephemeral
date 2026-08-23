"""GitHub webhook receiver endpoint.

GitHub marks a delivery as failed unless the server responds within 10
seconds, so heavy pull_request processing (clone + build + start, often
minutes) is handed off to a tracked background task and acknowledged
with 202 immediately after signature verification.
"""

from __future__ import annotations

import asyncio
import functools
import logging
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
    """Handle pull_request webhook events."""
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

    raw_body = await request.body()

    service = get_github_service()
    try:
        service.validate_webhook_signature(raw_body, x_hub_signature_256 or "")
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    event_type = x_github_event or "unknown"
    try:
        payload: dict[str, Any] = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event = parse_webhook_event(event_type, payload)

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

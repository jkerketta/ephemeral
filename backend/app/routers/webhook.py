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

from app.config import get_settings
from app.database import async_session
from app.readiness import is_configured
from app.schemas import WebhookEvent, WebhookResponse
from app.services.docker import DockerService
from app.services.github import GitHubService, WebhookVerificationError
from app.services.policy import evaluate, is_maintainer, warn_insecure_exposure

logger = logging.getLogger(__name__)

router = APIRouter()

_github_service: GitHubService | None = None

# B6: warn once per process when previews are public and unauthenticated.
_exposure_checked = False


def check_exposure_once() -> None:
    """Run :func:`warn_insecure_exposure` on the first webhook request."""
    global _exposure_checked  # noqa: PLW0603
    if _exposure_checked:
        return
    _exposure_checked = True
    warn_insecure_exposure(get_settings())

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


def _spawn_tracked(
    coro: Any, *, repository_full_name: str | None, pr_number: int | None
) -> None:
    """Run ``coro`` in a tracked background task (drained on shutdown)."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(
        functools.partial(
            _on_background_done,
            repository_full_name=repository_full_name,
            pr_number=pr_number,
        )
    )


def _spawn_pr_processing(event: WebhookEvent) -> None:
    """Process a PR event in a tracked background task.

    The per-(repo, pr) lock and idempotency checks live inside the
    pipeline itself, so serialization semantics are preserved here.
    """
    _spawn_tracked(
        handle_pull_request(event),
        repository_full_name=event.repository_full_name,
        pr_number=event.pr_number,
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
    repositories: list[str] | None = None
    pr_fields: dict[str, Any] = {}

    if event_type == "pull_request":
        pr_data = payload.get("pull_request", {})
        pr_number = pr_data.get("number")
        head = pr_data.get("head") or {}
        branch = head.get("ref")
        commit_sha = head.get("sha")
        pr_fields = _pr_trust_fields(payload, pr_data, head, repo_full_name)
    elif event_type == "installation":
        repositories = _repo_names(payload.get("repositories"))
    elif event_type == "installation_repositories":
        repositories = _repo_names(payload.get("repositories_removed"))

    account = installation.get("account") if isinstance(installation, dict) else None
    account_login = account.get("login") if isinstance(account, dict) else None

    return WebhookEvent(
        event_type=event_type,
        action=action,
        repository_full_name=repo_full_name,
        pr_number=pr_number,
        branch=branch,
        commit_sha=commit_sha,
        installation_id=installation_id,
        account_login=account_login,
        repositories=repositories,
        **pr_fields,
    )


def _pr_trust_fields(
    payload: dict[str, Any],
    pr_data: dict[str, Any],
    head: dict[str, Any],
    repo_full_name: str | None,
) -> dict[str, Any]:
    """Extract the trust-policy inputs (draft, fork, labels, sender)."""
    head_repo = head.get("repo")
    head_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    # A deleted fork arrives as ``head.repo: null``; a missing head repo
    # is treated the same way (fail closed: untrusted).
    is_fork = (
        not isinstance(head_name, str)
        or not isinstance(repo_full_name, str)
        or head_name.lower() != repo_full_name.lower()
    )
    labels = [
        entry["name"]
        for entry in pr_data.get("labels") or []
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    ]
    label_obj = payload.get("label")
    label = label_obj.get("name") if isinstance(label_obj, dict) else None
    sender = payload.get("sender")
    sender_login = sender.get("login") if isinstance(sender, dict) else None
    return {
        "draft": bool(pr_data.get("draft", False)),
        "is_fork": is_fork,
        "labels": labels,
        "label": label if isinstance(label, str) else None,
        "sender_login": sender_login if isinstance(sender_login, str) else None,
    }


def _repo_names(entries: Any) -> list[str] | None:
    """``[{"full_name": "o/r"}, ...]`` -> ``["o/r", ...]``; None if absent."""
    if not isinstance(entries, list):
        return None
    return [
        entry["full_name"]
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("full_name"), str)
        and "/" in entry["full_name"]
    ]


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

    decision = evaluate(event, get_settings())
    if not (decision.build or decision.destroy):
        logger.info(
            "PR event ignored: repo=%s pr=%s action=%s reason=%s",
            event.repository_full_name,
            event.pr_number,
            event.action,
            decision.reason,
        )
        return {"status": "ignored", "message": decision.reason}

    owner, repo = event.repository_full_name.split("/", 1)
    service = get_github_service()

    if decision.check_maintainer and not await is_maintainer(
        service, owner, repo, event.sender_login
    ):
        logger.info(
            "Fork label on repo=%s pr=%s added by %s, who lacks write "
            "access; not building",
            event.repository_full_name,
            event.pr_number,
            event.sender_login,
        )
        return {
            "status": "ignored",
            "message": "Fork label added by a non-maintainer",
        }

    async with async_session() as db:
        docker_service = DockerService(db_session=db)

        if decision.destroy:
            result = await service.teardown_preview(
                owner, repo, event.pr_number, docker_service=docker_service
            )
            await db.commit()
            return {"status": result["status"], "message": result["message"]}

        # Build: create_preview is an in-place upsert, so synchronize
        # never tears the old stack down first (no downtime gap).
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


async def teardown_installation_previews(
    repositories: list[str] | None, account_login: str | None
) -> int:
    """Tear down every preview of the given repos (or of an account).

    With a non-empty ``repositories`` list, targets are those repos' DB
    rows plus any labeled preview containers without a row. Without one,
    every DB row whose owner equals ``account_login`` (case-insensitive)
    is targeted — an account has at most one installation per app. Each
    teardown is committed on its own and a failure never stops the rest.
    Returns the number of previews torn down.
    """
    service = get_github_service()
    wanted = {name.lower() for name in repositories or []}
    owner = (account_login or "").lower()
    # (lowercased repo, pr) -> (repo as stored/sent, pr)
    targets: dict[tuple[str, int], tuple[str, int]] = {}

    async with async_session() as db:
        docker_service = DockerService(db_session=db)
        for row in await docker_service.list_preview_records():
            key = row.repository.lower()
            if wanted:
                matches = key in wanted
            else:
                matches = bool(owner) and key.split("/", 1)[0] == owner
            if matches:
                targets[(key, row.pr_number)] = (row.repository, row.pr_number)

        for full_name in repositories or []:
            try:
                numbers = await docker_service.labeled_pr_numbers(full_name)
            except Exception:  # noqa: BLE001 - discovery is best-effort
                logger.warning(
                    "Labeled preview discovery failed for repo=%s",
                    full_name,
                    exc_info=True,
                )
                continue
            for number in numbers:
                targets.setdefault(
                    (full_name.lower(), number), (full_name, number)
                )

        torn_down = 0
        for full_name, number in sorted(targets.values()):
            repo_owner, repo_name = full_name.split("/", 1)
            try:
                result = await service.teardown_preview(
                    repo_owner, repo_name, number, docker_service=docker_service
                )
                await db.commit()
            except Exception:  # noqa: BLE001 - keep tearing the rest down
                logger.exception(
                    "Teardown failed for repo=%s pr=%d", full_name, number
                )
                await db.rollback()
                continue
            if result.get("status") == "torn_down":
                torn_down += 1

    logger.info(
        "Installation teardown removed %d of %d preview(s) (account=%s)",
        torn_down,
        len(targets),
        account_login,
    )
    return torn_down


async def handle_installation(event: WebhookEvent) -> dict[str, str]:
    """Handle installation webhook events.

    ``deleted``/``suspend`` revoke our access to every repo of the
    installation, so their previews are torn down — in a tracked
    background task (teardown is slow), while the event itself is still
    acknowledged synchronously with 200.
    """
    logger.info(
        "Installation event: action=%s installation_id=%s",
        event.action,
        event.installation_id,
    )
    if event.action == "created":
        return {"status": "processed", "message": "Installation registered"}
    if event.action in ("deleted", "suspend"):
        if not (event.repositories or event.account_login):
            return {
                "status": "processed",
                "message": f"Installation {event.action}; nothing to tear down",
            }
        _spawn_tracked(
            teardown_installation_previews(
                event.repositories, event.account_login
            ),
            repository_full_name=f"installation:{event.installation_id}",
            pr_number=None,
        )
        return {
            "status": "processed",
            "message": f"Installation {event.action}; preview teardown scheduled",
        }
    return {
        "status": "ignored",
        "message": f"Unhandled installation action: {event.action}",
    }


async def handle_installation_repositories(
    event: WebhookEvent,
) -> dict[str, str]:
    """Tear down previews of repos removed from the installation."""
    logger.info(
        "Installation repositories event: action=%s installation_id=%s",
        event.action,
        event.installation_id,
    )
    if event.action != "removed":
        return {
            "status": "ignored",
            "message": (
                f"Unhandled installation_repositories action: {event.action}"
            ),
        }
    if not event.repositories:
        return {"status": "processed", "message": "No removed repositories"}
    _spawn_tracked(
        teardown_installation_previews(event.repositories, None),
        repository_full_name=",".join(event.repositories),
        pr_number=None,
    )
    return {
        "status": "processed",
        "message": (
            f"Preview teardown scheduled for "
            f"{len(event.repositories)} removed repo(s)"
        ),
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

    check_exposure_once()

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
    elif event_type == "installation_repositories":
        handler_result = await handle_installation_repositories(event)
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

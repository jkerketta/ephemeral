"""GitHub webhook receiver endpoint.

GitHub marks a delivery as failed unless the server responds within 10
seconds, so the webhook never builds: after signature verification it
records the delivery ID and the SHA-256 of the verified body (durable
replay protection, ``deliveries``),
evaluates the trust policy and inserts ``upsert``/``destroy`` rows into
the durable job queue (``app.services.jobs``) in one transaction, then
acknowledges. ``app.services.worker`` runs the jobs.

Everything runs inline before the response: enqueue is a couple of
INSERT/UPDATEs, and the only network call (the fork-label maintainer
lookup) is a single GitHub API request. No background tasks are spawned,
so a crash after the 2xx can never lose accepted work.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session
from app.models import Delivery
from app.readiness import is_configured
from app.schemas import WebhookEvent, WebhookResponse
from app.services import jobs, worker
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


# X-GitHub-Delivery is a GUID; the column is String(64). Anything longer
# is not from GitHub and would only make the insert fail with a 500.
MAX_DELIVERY_ID_LENGTH = 64

# Installation teardowns discover label-only previews (containers without a
# DB row) through the docker executor, which long builds can occupy; the
# lookup is bounded so the webhook still answers within GitHub's 10 s.
# Anything missed here is an orphan the reconciler destroys.
LABEL_DISCOVERY_TIMEOUT_SECONDS = 5.0


async def record_delivery(
    db: AsyncSession,
    delivery_id: str,
    repository: str | None,
    body_sha256: str | None = None,
) -> bool:
    """Record a delivery in ``deliveries``; False when already seen.

    Both the delivery ID and the SHA-256 of the verified body are unique:
    the ``X-GitHub-Delivery`` header is not covered by the HMAC, so a
    captured delivery replayed under a fresh ID is caught by its body.

    The row is flushed inside the caller's transaction, so it is
    committed together with the jobs the delivery enqueues: a delivery
    whose processing fails (rollback) may be redelivered. Rows expire
    after 24 h (pruned by the reconciler), after which an old body is
    accepted again; GitHub signs no timestamp, so that window is the limit.
    """
    db.add(
        Delivery(
            delivery_id=delivery_id,
            repository=repository,
            body_sha256=body_sha256,
        )
    )
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        logger.warning(
            "Duplicate webhook delivery '%s' (same delivery ID or same "
            "signed body) for repo=%s rejected (possible replay)",
            delivery_id,
            repository,
        )
        return False
    return True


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


async def handle_pull_request(
    event: WebhookEvent,
    db: AsyncSession | None = None,
    delivery_id: str | None = None,
) -> dict[str, str]:
    """Evaluate the trust policy for a PR event and enqueue its job.

    A build decision enqueues ``upsert`` (head branch + SHA), a destroy
    decision ``destroy``; coalescing happens in :func:`jobs.enqueue`.
    With ``db`` the caller owns the transaction (the webhook commits it
    together with the delivery row); without one a session is opened and
    committed here.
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

    # Early filter only: create_preview re-verifies the labeler from the
    # issue events API before every build (W2.4, policy.build_authorization_refusal).
    if decision.check_maintainer and not await is_maintainer(
        get_github_service(), owner, repo, event.sender_login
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

    kind = "destroy" if decision.destroy else "upsert"
    fields: dict[str, Any] = {
        "repository": event.repository_full_name,
        "pr_number": event.pr_number,
        "kind": kind,
        "branch": event.branch if kind == "upsert" else None,
        "sha": event.commit_sha if kind == "upsert" else None,
        "delivery_id": delivery_id,
        "reason": _job_reason(event.action),
    }
    if db is not None:
        await jobs.enqueue(db, **fields)
    else:
        async with async_session() as own:
            await jobs.enqueue(own, **fields)
            await own.commit()
        worker.notify()
    logger.info(
        "Queued %s job for repo=%s pr=%s (%s)",
        kind,
        event.repository_full_name,
        event.pr_number,
        decision.reason,
    )
    return {"status": "queued", "message": f"{kind} job queued"}


async def _labeled_numbers(
    docker_service: DockerService, full_name: str
) -> set[int]:
    """Best-effort, time-bounded label discovery for one repo."""
    try:
        return await asyncio.wait_for(
            docker_service.labeled_pr_numbers(full_name),
            timeout=LABEL_DISCOVERY_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - discovery is best-effort
        logger.warning(
            "Labeled preview discovery failed for repo=%s; the reconciler "
            "removes any orphans",
            full_name,
            exc_info=True,
        )
        return set()


async def enqueue_installation_teardowns(
    db: AsyncSession,
    repositories: list[str] | None,
    account_login: str | None,
    delivery_id: str | None = None,
) -> int:
    """Enqueue a ``destroy`` job for every preview of the repos/account.

    With a non-empty ``repositories`` list, targets are those repos' DB
    rows plus any labeled preview containers without a row. Without one,
    every DB row whose owner equals ``account_login`` (case-insensitive)
    is targeted — an account has at most one installation per app. The
    caller commits. Returns the number of jobs enqueued.
    """
    wanted = {name.lower() for name in repositories or []}
    owner = (account_login or "").lower()
    # (lowercased repo, pr) -> (repo as stored/sent, pr)
    targets: dict[tuple[str, int], tuple[str, int]] = {}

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
        for number in await _labeled_numbers(docker_service, full_name):
            targets.setdefault((full_name.lower(), number), (full_name, number))

    for full_name, number in sorted(targets.values()):
        await jobs.enqueue(
            db,
            repository=full_name,
            pr_number=number,
            kind="destroy",
            delivery_id=delivery_id,
            reason="installation",
        )

    logger.info(
        "Installation teardown queued %d destroy job(s) (account=%s)",
        len(targets),
        account_login,
    )
    return len(targets)


def _job_reason(action: str | None) -> str | None:
    """Map a PR action to a job reason (None when not a known reason)."""
    action = "draft" if action == "converted_to_draft" else action
    return action if action in jobs.REASONS else None


async def handle_installation(
    event: WebhookEvent, db: AsyncSession, delivery_id: str | None = None
) -> dict[str, str]:
    """Handle installation webhook events.

    ``deleted``/``suspend`` revoke our access to every repo of the
    installation, so a ``destroy`` job is enqueued for each of its
    previews; the event itself is acknowledged synchronously with 200.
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
        await enqueue_installation_teardowns(
            db, event.repositories, event.account_login, delivery_id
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
    event: WebhookEvent, db: AsyncSession, delivery_id: str | None = None
) -> dict[str, str]:
    """Enqueue teardowns for previews of repos removed from the installation."""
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
    await enqueue_installation_teardowns(db, event.repositories, None, delivery_id)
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

    Verifies the HMAC-SHA256 signature, requires ``X-GitHub-Delivery``
    (400 without it), parses the event, then records the delivery and
    enqueues any resulting jobs in one transaction
    before responding.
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

    # Replay protection keys on the delivery ID, so it is mandatory
    # (GitHub always sends one).
    delivery_id = (x_github_delivery or "").strip()
    if not delivery_id:
        raise HTTPException(
            status_code=400, detail="Missing X-GitHub-Delivery header"
        )
    if len(delivery_id) > MAX_DELIVERY_ID_LENGTH:
        raise HTTPException(
            status_code=400, detail="Invalid X-GitHub-Delivery header"
        )

    event_type = x_github_event or "unknown"
    try:
        # Parse the exact bytes that were HMAC-verified above (the body
        # was size-capped before buffering, so it is safe to hold).
        payload: dict[str, Any] = json.loads(raw_body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event = parse_webhook_event(event_type, payload)
    body_sha256 = hashlib.sha256(raw_body).hexdigest()

    async with async_session() as db:
        # Replay protection (durable, 24 h TTL): reject a delivery ID or a
        # signed body already seen.
        if not await record_delivery(
            db, delivery_id, event.repository_full_name, body_sha256
        ):
            raise HTTPException(
                status_code=409,
                detail="Duplicate delivery rejected",
            )

        handler_result: dict[str, str]
        if event_type == "pull_request":
            await handle_pull_request(event, db, delivery_id)
            handler_result = {
                "status": "accepted",
                "message": "Event accepted for background processing",
            }
        elif event_type == "installation":
            handler_result = await handle_installation(event, db, delivery_id)
        elif event_type == "installation_repositories":
            handler_result = await handle_installation_repositories(
                event, db, delivery_id
            )
        else:
            handler_result = {
                "status": "ignored",
                "message": f"Unhandled event type: {event_type}",
            }
        await db.commit()

    worker.notify()
    return JSONResponse(
        # PR events keep their 202 contract: the work happens in the worker.
        status_code=202 if event_type == "pull_request" else 200,
        content=WebhookResponse(
            status=handler_result["status"],
            event_type=event_type,
            message=handler_result["message"],
        ).model_dump(),
    )

"""GitHub API integration service.

Handles GitHub App authentication, webhook signature verification,
PR comment management, and event routing.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import tempfile
import time
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import jwt

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# SHA-256 hex digests: exactly 64 lowercase hex chars.
_HEX_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

# GitHub mints installation tokens valid for 1 hour and returns an
# ``expires_at`` ISO timestamp. We deliberately derive the cache
# lifetime from issuance time (55 minutes) instead of parsing response
# timestamps: it is immune to response-shape surprises and folds a
# safety margin into one constant.
INSTALLATION_TOKEN_TTL_SECONDS = 55 * 60

_preview_locks: dict[tuple[str, int], asyncio.Lock] = {}
_preview_locks_guard = asyncio.Lock()


async def _get_preview_lock(repo: str, pr_number: int) -> asyncio.Lock:
    """Return a per-PR asyncio.Lock, creating it if necessary."""
    key = (repo, pr_number)
    async with _preview_locks_guard:
        if key not in _preview_locks:
            _preview_locks[key] = asyncio.Lock()
        return _preview_locks[key]


class GitHubServiceError(Exception):
    """Base exception for GitHub service errors."""


class WebhookVerificationError(GitHubServiceError):
    """Raised when webhook signature verification fails."""


class GitHubAPIError(GitHubServiceError):
    """Raised when a GitHub API call fails.

    ``status_code`` carries the HTTP status when the failure came from a
    response, so callers can distinguish e.g. 401 (stale token) from 403.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GitHubService:
    """GitHub API integration service."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._private_key: str | None = None
        self._jwt_token: str | None = None
        self._jwt_expires_at: float = 0.0
        self._installation_tokens: dict[int, _CachedToken] = {}

    def _load_private_key(self) -> str:
        """Load the RSA private key from disk."""
        if self._private_key is not None:
            return self._private_key
        key_path = Path(self._settings.github_app_private_key_path)
        if not key_path.exists():
            raise GitHubServiceError(
                f"Private key not found at {key_path}"
            )
        self._private_key = key_path.read_text()
        return self._private_key

    def generate_jwt(self) -> str:
        """Generate a short-lived JWT for GitHub App authentication.

        The JWT is valid for 10 minutes (GitHub's maximum).
        Subsequent calls return the cached token until near expiry.
        """
        now = time.time()
        if self._jwt_token and now < self._jwt_expires_at:
            return self._jwt_token

        private_key = self._load_private_key()
        now_int = int(now)
        # GitHub recommends setting iat 60 seconds in the past so modest
        # host clock drift does not make the JWT "issued in the future".
        issued_at = now_int - 60
        payload = {
            "iat": issued_at,
            "exp": issued_at + 600,  # 10 minutes (GitHub's maximum)
            "iss": self._settings.github_app_id,
        }
        self._jwt_token = jwt.encode(payload, private_key, algorithm="RS256")
        self._jwt_expires_at = issued_at + 540  # refresh 1 min early
        return self._jwt_token

    async def get_installation_token(self, installation_id: int) -> str:
        """Exchange JWT for an installation access token.

        Tokens are cached and reused until near expiry; the cache
        lifetime is computed from issuance (55 minutes) rather than
        parsing the response's ``expires_at`` field.
        """
        now = time.time()
        cached = self._installation_tokens.get(installation_id)
        if cached and now < cached.expires_at:
            return cached.token

        jwt_token = self.generate_jwt()
        url = (
            f"{self._settings.github_api_base_url}"
            f"/app/installations/{installation_id}/access_tokens"
        )
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {jwt_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            if response.status_code != 201:
                raise GitHubAPIError(
                    f"Failed to get installation token: "
                    f"{response.status_code} {response.text}",
                    status_code=response.status_code,
                )
            data = response.json()
            self._installation_tokens[installation_id] = _CachedToken(
                token=data["token"],
                expires_at=now + INSTALLATION_TOKEN_TTL_SECONDS,
            )
            return data["token"]

    async def _call_with_fresh_token_on_401(
        self, owner: str, repo: str, operation: Any
    ) -> Any:
        """Run an authenticated API call, evicting the cached installation
        token exactly once on 401 and retrying with a freshly minted one.

        A 401 means the cached token was revoked/suspended/expired
        server-side; without eviction every call would keep failing until
        local expiry (~55 min).
        """
        token, installation_id = await self._get_token_for_repo(owner, repo)
        try:
            return await operation(token)
        except GitHubAPIError as exc:
            if exc.status_code != 401:
                raise
            logger.warning(
                "GitHub returned 401 for %s/%s; refreshing installation "
                "token and retrying once",
                owner,
                repo,
            )
            self._installation_tokens.pop(installation_id, None)
            fresh_token = await self.get_installation_token(installation_id)
            return await operation(fresh_token)

    def validate_webhook_signature(
        self, payload: bytes, signature_header: str
    ) -> bool:
        """Validate HMAC-SHA256 webhook signature.

        Args:
            payload: The raw request body bytes.
            signature_header: The value of the X-Hub-Signature-256 header.

        Returns:
            True if signature is valid.

        Raises:
            WebhookVerificationError: If signature is missing or invalid,
                or if no webhook secret is configured (fail-closed).
        """
        if not self._settings.secret_configured:
            # Fail closed: an empty/whitespace secret is public knowledge
            # and would let anyone forge valid signatures. Reject every
            # delivery until GITHUB_WEBHOOK_SECRET is configured.
            raise WebhookVerificationError(
                "Webhook secret not configured; rejecting delivery"
            )

        if not signature_header:
            raise WebhookVerificationError("Missing signature header")

        if not signature_header.startswith("sha256="):
            raise WebhookVerificationError("Invalid signature format")

        expected_sig = signature_header[7:]  # strip "sha256="
        # compare_digest raises TypeError on non-ASCII strings (which
        # Starlette headers can carry via latin-1); enforce the exact
        # lowercase-hex digest shape first so garbage is a clean 401.
        if _HEX_DIGEST_RE.fullmatch(expected_sig) is None:
            raise WebhookVerificationError("Invalid signature")
        computed = hmac.new(
            self._settings.github_webhook_secret.encode("utf-8"),
            payload,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected_sig, computed):
            raise WebhookVerificationError("Invalid signature")
        return True

    async def post_pr_comment(
        self, owner: str, repo: str, pr_number: int, body: str
    ) -> dict:
        """Post a comment on a pull request.

        Returns the created comment data from the GitHub API.
        """

        async def send(token: str) -> dict:
            url = (
                f"{self._settings.github_api_base_url}"
                f"/repos/{owner}/{repo}/issues/{pr_number}/comments"
            )
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                    json={"body": body},
                )
                if response.status_code not in (200, 201):
                    raise GitHubAPIError(
                        f"Failed to post comment: "
                        f"{response.status_code} {response.text}",
                        status_code=response.status_code,
                    )
                return response.json()

        return await self._call_with_fresh_token_on_401(owner, repo, send)

    async def update_pr_comment(
        self,
        owner: str,
        repo: str,
        comment_id: int,
        body: str,
    ) -> dict:
        """Update an existing PR comment.

        Returns the updated comment data from the GitHub API.
        """

        async def send(token: str) -> dict:
            url = (
                f"{self._settings.github_api_base_url}"
                f"/repos/{owner}/{repo}/issues/comments/{comment_id}"
            )
            async with httpx.AsyncClient() as client:
                response = await client.patch(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                    json={"body": body},
                )
                if response.status_code != 200:
                    raise GitHubAPIError(
                        f"Failed to update comment: "
                        f"{response.status_code} {response.text}",
                        status_code=response.status_code,
                    )
                return response.json()

        return await self._call_with_fresh_token_on_401(owner, repo, send)

    async def get_pr_details(self, owner: str, repo: str, pr_number: int) -> dict:
        """Fetch PR details from GitHub API."""

        async def send(token: str) -> dict:
            url = (
                f"{self._settings.github_api_base_url}"
                f"/repos/{owner}/{repo}/pulls/{pr_number}"
            )
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                )
                if response.status_code != 200:
                    raise GitHubAPIError(
                        f"Failed to get PR details: "
                        f"{response.status_code} {response.text}",
                        status_code=response.status_code,
                    )
                return response.json()

        return await self._call_with_fresh_token_on_401(owner, repo, send)

    async def create_commit_status(
        self,
        owner: str,
        repo: str,
        sha: str,
        state: str,
        description: str,
        target_url: str | None = None,
    ) -> None:
        """Post commit status to GitHub."""

        async def send(token: str) -> None:
            url = (
                f"{self._settings.github_api_base_url}"
                f"/repos/{owner}/{repo}/statuses/{sha}"
            )
            payload: dict = {
                "state": state,
                "description": description,
                "context": "ephemeral/preview",
            }
            if target_url:
                payload["target_url"] = target_url
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                    json=payload,
                )
                if response.status_code not in (200, 201):
                    raise GitHubAPIError(
                        f"Failed to create commit status: "
                        f"{response.status_code} {response.text}",
                        status_code=response.status_code,
                    )

        await self._call_with_fresh_token_on_401(owner, repo, send)

    async def _get_token_for_repo(self, owner: str, repo: str) -> tuple[str, int]:
        """Get an installation token for a repository.

        Fetches the installation ID for the repo, then exchanges
        for an access token. Returns ``(token, installation_id)`` so
        callers can evict exactly this installation's cache entry.
        """
        jwt_token = self.generate_jwt()
        url = (
            f"{self._settings.github_api_base_url}"
            f"/repos/{owner}/{repo}/installation"
        )
        async with httpx.AsyncClient() as client:
            response = await client.get(
                url,
                headers={
                    "Authorization": f"Bearer {jwt_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            if response.status_code != 200:
                raise GitHubAPIError(
                    f"Failed to get installation for {owner}/{repo}: "
                    f"{response.status_code} {response.text}",
                    status_code=response.status_code,
                )
            installation_id = response.json()["id"]
        token = await self.get_installation_token(installation_id)
        return token, installation_id

    # --- Preview lifecycle (Phase 3) ---

    async def _notify_best_effort(
        self, what: str, full_repo: str, pr_number: int, call: Any
    ) -> None:
        """Await a GitHub notification call; log and swallow any failure.

        Provisioning is never rolled back because GitHub was unreachable,
        rate-limited or returned 403: the preview stays up and recorded.
        """
        try:
            await call
        except Exception:  # noqa: BLE001 - notifications are best-effort
            logger.warning(
                "GitHub %s failed for repo=%s pr=%d; preview state is kept",
                what,
                full_repo,
                pr_number,
                exc_info=True,
            )

    async def _cleanup_stack_best_effort(
        self, docker_service: Any, project: str, pr_number: int
    ) -> None:
        """Best-effort ``compose down`` for a half-provisioned stack.

        No -f here: the temp checkout is already gone, so Compose
        resolves the project from its container-label metadata.
        """
        from app.services.docker import get_docker_executor

        try:
            await asyncio.get_running_loop().run_in_executor(
                get_docker_executor(), docker_service.compose_down, project
            )
        except Exception:  # noqa: BLE001 - best-effort cleanup
            logger.warning(
                "Best-effort compose down failed for project=%s "
                "(pr=%d); stack may be orphaned",
                project,
                pr_number,
                exc_info=True,
            )

    async def create_preview(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        branch: str,
        commit_sha: str,
        *,
        docker_service: Any | None = None,
    ) -> dict[str, str | None]:
        """Create a preview environment for a PR.

        Clones the PR branch once, detects a docker-compose.yml, and either
        brings up a Compose stack (attaching Traefik to its web service) or
        builds/starts a single image.

        State: the (repo, pr) row is written (``building``) and committed
        at the start of the attempt, flipped to ``running`` and committed
        right after provisioning — before any GitHub call — or to
        ``failed`` on a Docker error. GitHub notifications are best-effort
        and can never lose the record or unwind provisioning.
        """
        from app.services.docker import (
            DockerService,
            DockerServiceError,
            get_docker_executor,
            preview_hostname,
            traefik_labels,
        )

        if docker_service is None:
            docker_service = DockerService(db_session=None)

        full_repo = f"{owner}/{repo}"
        repo_url = f"https://github.com/{full_repo}.git"
        scope = preview_scope(full_repo)
        db = docker_service._db

        lock = await _get_preview_lock(full_repo, pr_number)
        async with lock:
            # Idempotency: check if preview already exists
            if db is not None:
                existing = await docker_service.get_preview_by_pr(pr_number, full_repo)
                if existing and existing.status == "running":
                    logger.info(
                        "Preview already running for pr=%d repo=%s, skipping duplicate",
                        pr_number,
                        full_repo,
                    )
                    preview_url = existing.url or (
                        "https://"
                        + preview_hostname(
                            pr_number, self._settings.traefik_domain, scope
                        )
                    )
                    return {
                        "status": "created",
                        "preview_url": preview_url,
                        "container_id": existing.container_id,
                    }

                # Record the attempt durably before any slow work, so a
                # crash/restart mid-build leaves a row teardown can find.
                await docker_service.upsert_preview_record(
                    pr_number,
                    full_repo,
                    branch=branch,
                    commit_sha=commit_sha,
                    status="building",
                )
                await db.commit()

            loop = asyncio.get_running_loop()

            is_stack = False
            project: str | None = None
            compose_file: Path | None = None
            container_id: str | None = None
            persisted = False

            try:
                with tempfile.TemporaryDirectory(prefix="ephemeral-") as tmpdir:
                    clone_dir = await docker_service.clone_repo(
                        repo_url, branch, commit_sha, Path(tmpdir) / "repo"
                    )
                    compose_file = await loop.run_in_executor(
                        get_docker_executor(), docker_service.get_compose_file, clone_dir
                    )
                    is_stack = compose_file is not None

                    if is_stack:
                        project = _stack_project(full_repo, pr_number)

                        # The recreated web container joins the shared
                        # Traefik network, so make sure it exists.
                        await docker_service._ensure_network()

                        container_ids: list[str] = await loop.run_in_executor(
                            get_docker_executor(),
                            partial(
                                docker_service.compose_up,
                                project,
                                clone_dir,
                                compose_file,
                                repo_full_name=full_repo,
                            ),
                        )
                        logger.info(
                            "Compose stack up for pr=%d (%d containers)",
                            pr_number,
                            len(container_ids),
                        )
                        preview_url = await loop.run_in_executor(
                            get_docker_executor(),
                            partial(
                                docker_service.attach_traefik,
                                container_ids,
                                pr_number,
                                scope,
                                repo_full_name=full_repo,
                            ),
                        )
                        image_tag = None
                    else:
                        image_tag = await docker_service.build_image(
                            repo_url, branch, commit_sha, repo_path=clone_dir
                        )

                        await docker_service._ensure_network()

                        container_name = _container_name(full_repo, pr_number)
                        labels = traefik_labels(
                            pr_number,
                            self._settings.traefik_domain,
                            self._settings.default_port,
                            scope,
                            repo_full_name=full_repo,
                        )

                        container_id = await docker_service.start_container(
                            image_tag, container_name, labels, pr_number=pr_number
                        )

                        preview_url = (
                            "https://"
                            + preview_hostname(
                                pr_number, self._settings.traefik_domain, scope
                            )
                        )

                # Persist + COMMIT before notifying GitHub: a failing
                # status/comment call must never lose the record (R5).
                if db is not None:
                    await docker_service.upsert_preview_record(
                        pr_number,
                        full_repo,
                        branch=branch,
                        commit_sha=commit_sha,
                        status="running",
                        container_id=container_id,
                        image_tag=image_tag,
                        preview_url=preview_url,
                        stack=is_stack,
                    )
                    await db.commit()
                persisted = True

            except DockerServiceError as exc:
                logger.error("Failed to create preview for pr=%d: %s", pr_number, exc)

                # A partially-up stack must not leak.
                if is_stack and project is not None:
                    await self._cleanup_stack_best_effort(
                        docker_service, project, pr_number
                    )

                if db is not None:
                    await docker_service.upsert_preview_record(
                        pr_number,
                        full_repo,
                        branch=branch,
                        commit_sha=commit_sha,
                        status="failed",
                        stack=is_stack,
                    )
                    await db.commit()

                await self._notify_best_effort(
                    "commit status",
                    full_repo,
                    pr_number,
                    self.create_commit_status(
                        owner, repo, commit_sha, "failure", "Preview creation failed"
                    ),
                )
                await self._notify_best_effort(
                    "PR comment",
                    full_repo,
                    pr_number,
                    self.post_pr_comment(
                        owner, repo, pr_number,
                        "⚠️ **Preview environment creation failed.**\n\n"
                        "Please check the server logs for details.",
                    ),
                )

                return {"status": "failed", "message": "Preview creation failed"}

            except Exception:
                # Non-Docker failure (e.g. the DB persist raised): nothing
                # durable points at what was provisioned, so it must not
                # orphan. Tear it down best-effort, then let the original
                # error propagate.
                logger.exception(
                    "Unexpected error creating preview for pr=%d", pr_number
                )

                if is_stack and project is not None:
                    await self._cleanup_stack_best_effort(
                        docker_service, project, pr_number
                    )
                elif container_id is not None and not persisted:
                    try:
                        await docker_service.stop_container(container_id)
                    except Exception:  # noqa: BLE001 - best-effort cleanup
                        logger.warning(
                            "Best-effort removal of container %s failed "
                            "(pr=%d); container may be orphaned",
                            container_id[:12],
                            pr_number,
                            exc_info=True,
                        )

                raise

            await self._notify_best_effort(
                "commit status",
                full_repo,
                pr_number,
                self.create_commit_status(
                    owner,
                    repo,
                    commit_sha,
                    "success",
                    f"Preview ready at {preview_url}",
                    target_url=preview_url or None,
                ),
            )
            await self._notify_best_effort(
                "PR comment",
                full_repo,
                pr_number,
                self.post_pr_comment(
                    owner,
                    repo,
                    pr_number,
                    f"🚀 **Preview environment ready!**\n\n"
                    f"🔗 {preview_url}\n\n"
                    + (
                        f"Stack: `{len(container_ids)} containers`"
                        if is_stack
                        else f"Container: `{(container_id or '')[:12]}`"
                    ),
                ),
            )

            return {
                "status": "created",
                "preview_url": preview_url,
                "container_id": container_id,
            }

    async def teardown_preview(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        docker_service: Any | None = None,
    ) -> dict[str, str]:
        """Tear down a preview environment.

        Stops and removes the Docker container (or Compose stack), then
        removes the DB record. When there is no row — or the row has no
        container (crash mid-build, failed attempt) — the ownership
        labels and both the current and legacy Compose project names are
        swept best-effort, so nothing is left orphaned.
        """
        from app.services.docker import (
            DockerService,
            DockerServiceError,
            get_docker_executor,
        )

        if docker_service is None:
            docker_service = DockerService(db_session=None)

        full_repo = f"{owner}/{repo}"

        # Serialize against create_preview for the same (repo, pr) so a
        # synchronize event cannot teardown while a create is mid-flight.
        lock = await _get_preview_lock(full_repo, pr_number)
        async with lock:
            try:
                if docker_service._db is not None:
                    record = await docker_service.get_preview_by_pr(
                        pr_number, full_repo
                    )
                else:
                    record = None

                is_stack = record is not None and bool(
                    getattr(record, "stack", False)
                )
                incomplete = record is None or not record.container_id

                if is_stack or incomplete:
                    failures = await self._compose_down_all(
                        docker_service, full_repo, pr_number
                    )
                    if is_stack and failures:
                        # Keep the row so a later event can retry.
                        raise DockerServiceError(
                            f"compose down failed for {failures} project(s)"
                        )

                if record is not None and record.container_id and not is_stack:
                    await docker_service.stop_container(record.container_id)
                elif incomplete:
                    try:
                        await docker_service.remove_labeled_previews(
                            full_repo, pr_number
                        )
                    except Exception:  # noqa: BLE001 - best-effort fallback
                        logger.warning(
                            "Label-based preview cleanup failed for "
                            "repo=%s pr=%d",
                            full_repo,
                            pr_number,
                            exc_info=True,
                        )

                if docker_service._db is not None:
                    await docker_service.delete_preview_record(pr_number, full_repo)

                return {"status": "torn_down", "message": "Preview environment removed"}

            except DockerServiceError as exc:
                logger.error(
                    "Failed to teardown preview for pr=%d: %s", pr_number, exc
                )
                return {"status": "failed", "message": "Preview teardown failed"}

    async def _compose_down_all(
        self, docker_service: Any, full_repo: str, pr_number: int
    ) -> int:
        """``compose down`` the current and legacy project names.

        No checkout exists at teardown, so Compose resolves each project
        from its container-label metadata; down on a project that does
        not exist is a no-op. Returns the number of failed downs (each
        failure is logged, never raised).
        """
        from app.services.docker import get_docker_executor

        projects = [_stack_project(full_repo, pr_number)]
        legacy = _legacy_stack_project(full_repo, pr_number)
        # Compose rejects uppercase project names, so a legacy name with
        # uppercase can never have been brought up — skip it.
        if legacy not in projects and legacy == legacy.lower():
            projects.append(legacy)
        loop = asyncio.get_running_loop()
        failures = 0
        for project in projects:
            try:
                await loop.run_in_executor(
                    get_docker_executor(), docker_service.compose_down, project
                )
            except Exception:  # noqa: BLE001 - logged and counted
                failures += 1
                logger.warning(
                    "compose down failed for project=%s (pr=%d)",
                    project,
                    pr_number,
                    exc_info=True,
                )
        return failures


_SLUG_INVALID_RE = re.compile(r"[^a-z0-9-]")
_SLUG_DASHES_RE = re.compile(r"-+")
# Per-part cap inside the scope: 20 + 1 + 20 + 1 + 6 = 48 chars max, so
# ``pr-<n>-<scope>`` stays within the 63-char DNS label limit for any
# realistic PR number.
_SCOPE_PART_MAX = 20


def _slug(value: str) -> str:
    """Lowercase DNS/Compose-safe slug: ``[a-z0-9-]``, no edge dashes."""
    lowered = _SLUG_INVALID_RE.sub("-", value.lower())
    return _SLUG_DASHES_RE.sub("-", lowered).strip("-")


def _scope_part(value: str, fallback: str) -> str:
    """Slug truncated to the per-part cap; never empty."""
    part = _slug(value)[:_SCOPE_PART_MAX].strip("-")
    return part or fallback


def preview_scope(full_repo: str) -> str:
    """Injective, lowercase, DNS-safe scope for an ``owner/repo``.

    ``scope = <slug(owner)[:20]>-<slug(repo)[:20]>-<hash6>`` where
    ``hash6`` is the first 6 hex chars of sha1(lowercase ``owner/repo``).
    The hash keeps distinct repos distinct even when their slugs collide
    (``ab/c`` vs ``a/bc``, punctuation folding, truncation), while
    case-only variants (GitHub names are case-insensitive) map to the
    same scope. Every name derived from it — Compose project, container,
    Traefik router, hostname — inherits those properties.
    """
    owner, _, repo = full_repo.partition("/")
    digest = hashlib.sha1(  # noqa: S324 - naming hash, not security
        full_repo.lower().encode("utf-8")
    ).hexdigest()[:6]
    return f"{_scope_part(owner, 'o')}-{_scope_part(repo, 'r')}-{digest}"


def _stack_project(full_repo: str, pr_number: int) -> str:
    """Compose project name scoped per (repo, PR).

    PR numbers are only unique per repository, so the compose project —
    and every name derived from it (containers, networks, Traefik
    routers) — must include the repo to avoid cross-repo collisions.
    The ``ephemeral-pr-`` prefix is contractual (image sweep, scripts).
    """
    return f"ephemeral-pr-{pr_number}-{preview_scope(full_repo)}"


def _container_name(full_repo: str, pr_number: int) -> str:
    """Single-image container name: owner-aware, so no cross-owner clash."""
    return f"ephemeral-pr-{pr_number}-{preview_scope(full_repo)}"


def _safe_name(value: str) -> str:
    """LEGACY (pre-2026-11-23) sanitizer — non-injective, keeps case.

    Only used to derive names of previews created before the naming
    change so teardown can still find them. Never use for new names.
    """
    return re.sub(r"[^a-zA-Z0-9-]", "", value)[:64]


def _legacy_stack_project(full_repo: str, pr_number: int) -> str:
    """Compose project name used before the 2026-11-23 naming change."""
    return f"ephemeral-pr-{pr_number}-{_safe_name(full_repo)}"


class _CachedToken:
    """Internal cache entry for an installation access token."""

    __slots__ = ("token", "expires_at")

    def __init__(self, token: str, expires_at: float) -> None:
        self.token = token
        self.expires_at = expires_at

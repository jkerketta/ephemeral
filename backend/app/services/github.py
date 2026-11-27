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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt

from app import metrics
from app.config import Settings, get_settings
from app.services import ingress
from app.services.notify import NotifyContext, PreviewNotifier, StickyNotifier

logger = logging.getLogger(__name__)

# SHA-256 hex digests: exactly 64 lowercase hex chars.
_HEX_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

# GitHub mints installation tokens valid for 1 hour and returns an
# ``expires_at`` ISO timestamp. We deliberately derive the cache
# lifetime from issuance time (55 minutes) instead of parsing response
# timestamps: it is immune to response-shape surprises and folds a
# safety margin into one constant.
INSTALLATION_TOKEN_TTL_SECONDS = 55 * 60

# Issue events pagination for the build-time fork-label check (W2.4).
ISSUE_EVENTS_PER_PAGE = 100
ISSUE_EVENTS_MAX_PAGES = 10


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
        # PR feedback goes ONLY through the notifier (plan §1.11).
        self.notifier: PreviewNotifier = StickyNotifier(self)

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

    async def get_issue_events(
        self, owner: str, repo: str, number: int
    ) -> list[dict[str, Any]]:
        """Every issue event of a PR (``per_page=100``, ≤ 10 pages).

        Raises GitHubAPIError on any non-200 page, a malformed payload, or
        when the cap is hit with more pages left: the caller needs the
        complete (newest) history, so a truncated one is an error.
        """

        async def send(token: str) -> list[dict[str, Any]]:
            url = (
                f"{self._settings.github_api_base_url}"
                f"/repos/{owner}/{repo}/issues/{number}/events"
            )
            events: list[dict[str, Any]] = []
            async with httpx.AsyncClient() as client:
                for page in range(1, ISSUE_EVENTS_MAX_PAGES + 1):
                    response = await client.get(
                        url,
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Accept": "application/vnd.github+json",
                        },
                        params={"per_page": ISSUE_EVENTS_PER_PAGE, "page": page},
                    )
                    if response.status_code != 200:
                        raise GitHubAPIError(
                            f"Failed to list issue events: {response.status_code}",
                            status_code=response.status_code,
                        )
                    batch = response.json()
                    if not isinstance(batch, list):
                        raise GitHubAPIError("issue events payload is not a list")
                    events.extend(e for e in batch if isinstance(e, dict))
                    if len(batch) < ISSUE_EVENTS_PER_PAGE:
                        return events
            raise GitHubAPIError(
                f"more than {ISSUE_EVENTS_MAX_PAGES * ISSUE_EVENTS_PER_PAGE} "
                "issue events; history too long to verify"
            )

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
        installation_id = await self._installation_id_for_repo(owner, repo)
        token = await self.get_installation_token(installation_id)
        return token, installation_id

    async def _installation_id_for_repo(self, owner: str, repo: str) -> int:
        """The App installation id covering ``owner/repo``."""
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
            return response.json()["id"]

    async def get_fetch_token(self, owner: str, repo: str) -> str:
        """A token for the PR fetch only: this one repository, ``contents:
        read`` (L4).

        Minted per fetch and never cached, so it is never confused with
        the installation-wide token used for comments, statuses and
        deployments. The fetch hands it to a git subprocess that talks to
        a PR-controlled remote ref; downscoping limits what a leak could do.
        """
        installation_id = await self._installation_id_for_repo(owner, repo)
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
                json={"repositories": [repo], "permissions": {"contents": "read"}},
            )
        if response.status_code != 201:
            raise GitHubAPIError(
                f"Failed to get a scoped fetch token: {response.status_code} "
                f"{response.text}",
                status_code=response.status_code,
            )
        return response.json()["token"]

    # --- Preview lifecycle (plan §1.5) ---

    async def _notify(self, what: str, call: Any) -> None:
        """Await a notifier call; log and swallow any failure.

        Notifiers are best-effort by contract; this guard keeps a buggy
        one from ever unwinding provisioning or state (R5).
        """
        try:
            await call
        except Exception:  # noqa: BLE001 - notifications are best-effort
            logger.warning("Notifier %s failed; preview state is kept", what, exc_info=True)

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

    async def _installation_token(self, owner: str, repo: str) -> str:
        """Repo-scoped read-only token for the PR fetch, as a pipeline failure."""
        from app.services.docker import DockerServiceError

        try:
            token = await self.get_fetch_token(owner, repo)
        except (GitHubServiceError, httpx.HTTPError, KeyError) as exc:
            raise DockerServiceError(
                f"could not obtain a GitHub installation token for "
                f"{owner}/{repo}: {exc}"
            ) from exc
        return token

    async def _egress_guard_refusal(self) -> str | None:
        """W2.3: refuse when the egress guard is inactive (non-local ingress).

        ``local`` ingress or ``EPHEMERAL_ALLOW_UNGUARDED=true`` only log a
        warning. An invalid ingress value counts as non-local (fail closed).
        """
        from app.services.docker import egress_guard_status

        settings = self._settings
        status = await egress_guard_status(settings)
        if status.active:
            return None
        try:
            mode = ingress.ingress_mode(settings)
        except ValueError:
            mode = settings.ingress
        if mode == "local":
            logger.warning(
                "Egress guard inactive (%s); building anyway because "
                "EPHEMERAL_INGRESS=local",
                status.detail,
            )
            return None
        if settings.allow_unguarded:
            logger.warning(
                "Egress guard inactive (%s); building anyway because "
                "EPHEMERAL_ALLOW_UNGUARDED=true: this preview can reach the "
                "LAN, the host and cloud metadata",
                status.detail,
            )
            return None
        return (
            f"egress guard inactive: {status.detail}; preview not built. "
            f"Start the egress guard (`ephemeral start`) so container "
            f"'{settings.guard_container}' is running and healthy, or set "
            "EPHEMERAL_ALLOW_UNGUARDED=true to build without network isolation"
        )

    async def _admission(
        self,
        docker_service: Any,
        record: Any,
        was_running: bool,
        owner: str = "",
        repo: str = "",
        pr_number: int = 0,
    ) -> tuple[str | None, bool]:
        """``(refusal, is_fork)``: why this build must not start (None =
        go) and whether the PR comes from a fork (True when unknown, H4).

        Checked after the row is recorded as ``building`` and before the
        fetch: disk guard, egress guard (W2.3), build-time fork
        authorization (W2.4), preview cap. A PR that already had a running
        preview (a rebuild) never counts against the cap; the other checks
        apply to every build.
        """
        from app.services.docker import disk_guard_reason
        from app.services.policy import build_authorization

        reason = disk_guard_reason(self._settings)
        if reason:
            return reason, True
        reason = await self._egress_guard_refusal()
        if reason:
            return reason, True
        auth = await build_authorization(self, owner, repo, pr_number, self._settings)
        if auth.refusal:
            return auth.refusal, auth.is_fork
        cap = self._settings.max_previews
        if docker_service._db is None or record is None or was_running or cap <= 0:
            return None, auth.is_fork
        active = await docker_service.count_active_previews(exclude_id=record.id)
        if active >= cap:
            return (
                f"preview limit reached ({active} active); close another PR "
                "or raise EPHEMERAL_MAX_PREVIEWS"
            ), auth.is_fork
        return None, auth.is_fork

    async def create_preview(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        branch: str,
        commit_sha: str,
        *,
        docker_service: Any | None = None,
        reset_ttl: bool = True,
    ) -> dict[str, str | None]:
        """Create or update (upsert) the preview for a PR head.

        Handles both ``opened`` and ``synchronize``: the compose project is
        rebuilt and ``up`` replaces changed containers in place, so a
        failed rebuild keeps the last good preview serving (R9).

        Pipeline (plan §1.5): row ``building`` + commit → notifier
        ``building`` → authenticated ``refs/pull/<n>/head`` fetch with SHA
        verification (superseded → skipped silently) → compose resolve +
        two-pass policy → generated override → ``build`` → ``up --wait``
        → HTTP probe → row ``running`` + commit → notifier ``ready``. On
        failure: row ``failed`` with reason + sanitized log tail, commit,
        notifier ``failed``.
        """
        from app.services.docker import (
            AdmissionRefusedError,
            DockerService,
            DockerServiceError,
            LabelPolicyError,
            SupersededError,
            expected_container_labels,
            preview_hostname,
            render_override,
            sanitize_log_tail,
            scrub_secrets,
        )

        if docker_service is None:
            docker_service = DockerService(db_session=None)

        full_repo = f"{owner}/{repo}"
        scope = preview_scope(full_repo)
        project = _stack_project(full_repo, pr_number)
        hostname = preview_hostname(pr_number, self._settings.traefik_domain, scope)
        router = f"preview-{scope}-{pr_number}".lower()
        url = ingress.preview_url(hostname, self._settings)
        db = docker_service._db

        lock = await _get_preview_lock(full_repo, pr_number)
        async with lock:
            record = None
            previous: tuple[str, str, str] | None = None
            was_running = False
            if db is not None:
                record = await docker_service.get_preview_by_pr(pr_number, full_repo)
                if (
                    record is not None
                    and record.status == "running"
                    and record.served_sha == commit_sha
                ):
                    logger.info(
                        "Preview for pr=%d repo=%s already serves %s; skipping",
                        pr_number,
                        full_repo,
                        commit_sha[:12],
                    )
                    return {
                        "status": "created",
                        "preview_url": record.url or url,
                        "container_id": record.container_id,
                    }
                # Record the attempt durably before any slow work, so a
                # crash/restart mid-build leaves a row teardown can find.
                if record is None:
                    record = await docker_service.create_preview_record(
                        pr_number=pr_number,
                        repo=full_repo,
                        branch=branch,
                        commit_sha=commit_sha,
                        stack=True,
                        status="building",
                    )
                else:
                    previous = (record.status, record.branch, record.commit_sha)
                    was_running = record.status == "running"
                    record.branch = branch
                    record.commit_sha = commit_sha
                    record.status = "building"
                # TTL input: the last real PR activity (reconciler, C2).
                # Reconciler/admin rebuilds (reset_ttl=False) keep it.
                if reset_ttl or record.last_push_at is None:
                    record.last_push_at = datetime.now(timezone.utc)
                await db.commit()

            ctx = NotifyContext(owner, repo, pr_number, commit_sha, record)
            await self._notify("building", self.notifier.building(ctx))

            started = time.monotonic()
            was_serving = bool(record is not None and record.served_sha)
            legacy_container = (
                record.container_id
                if record is not None and record.container_id and not record.stack
                else None
            )
            token: str | None = None
            stage = "admission"
            try:
                refusal, is_fork = await self._admission(
                    docker_service, record, was_running, owner, repo, pr_number
                )
                if refusal:
                    raise AdmissionRefusedError(refusal)
                stage = "fetch"
                token = await self._installation_token(owner, repo)
                with tempfile.TemporaryDirectory(prefix="ephemeral-") as tmpdir:
                    checkout = Path(tmpdir) / "repo"
                    # Generated files live OUTSIDE the checkout, so PR
                    # content can neither pre-place nor reference them.
                    work = Path(tmpdir) / "generated"
                    work.mkdir(mode=0o700)
                    env_file = work / "compose.env"
                    env_file.write_text("")

                    await docker_service.fetch_pr_head(
                        owner, repo, pr_number, commit_sha, checkout, token=token
                    )
                    stage = "policy"
                    compose_file, model = await docker_service.prepare_compose(
                        checkout, project, full_repo, env_file, is_fork=is_fork
                    )
                    naming = {
                        "settings": self._settings,
                        "repo_full_name": full_repo,
                        "pr_number": pr_number,
                        "sha": commit_sha,
                        "preview_id": str(record.id) if record is not None else "",
                        "router": router,
                        "hostname": hostname,
                        "project": project,
                    }
                    override = work / "override.yml"
                    override.write_text(
                        render_override(model, is_fork=is_fork, **naming)
                    )
                    expected = expected_container_labels(model, **naming)
                    files = [compose_file, override]

                    stage = "build"
                    builder = await docker_service.ensure_builder(full_repo)
                    await docker_service.compose_build(
                        project, files, checkout, env_file, builder=builder
                    )
                    # Vet image labels before any container is touched,
                    # so a refused revision keeps the old preview (H1).
                    stage = "labels"
                    await docker_service.compose_stage(
                        project, files, checkout, env_file,
                        model=model, expected=expected,
                    )

                    if legacy_container:
                        # A pre-V2 row's lone container shares the router
                        # name; retire it before the stack takes over.
                        try:
                            await docker_service.stop_container(legacy_container)
                        except Exception:  # noqa: BLE001 - best-effort
                            logger.warning(
                                "Could not remove legacy container %s",
                                legacy_container[:12],
                                exc_info=True,
                            )
                    stage = "up"
                    # Compose recreates a network whose config diverged
                    # (e.g. first rebuild after an upgrade); a foreign
                    # Traefik endpoint would make that fail, so detach it
                    # for the duration of `up` (C2).
                    await docker_service.detach_traefik(project)
                    try:
                        await docker_service.compose_up_wait(
                            project, files, checkout, env_file, expected=expected
                        )
                    except LabelPolicyError:
                        raise
                    except DockerServiceError as exc:
                        raise DockerServiceError(
                            f"preview did not become ready: {exc}", output=exc.output
                        ) from exc
                try:
                    await docker_service.connect_traefik(project)
                except DockerServiceError as exc:
                    raise DockerServiceError(f"preview did not become ready: {exc}") from exc
                await docker_service.wait_ready(hostname)

            except SupersededError as exc:
                logger.info(
                    "Skipping preview for pr=%d repo=%s: %s", pr_number, full_repo, exc
                )
                if db is not None and record is not None and previous is not None:
                    record.status, record.branch, record.commit_sha = previous
                    await db.commit()
                metrics.BUILDS.labels(result="superseded").inc()
                return {"status": "superseded", "message": "PR head moved; skipped"}

            except DockerServiceError as exc:
                reason = scrub_secrets(str(exc), token)[:4000]
                log_tail = sanitize_log_tail(exc.output, token) or None
                logger.error(
                    "Failed to create preview for pr=%d repo=%s: %s",
                    pr_number,
                    full_repo,
                    reason,
                )
                if stage in ("build", "up") and not was_serving:
                    # Nothing was serving before: don't leak a half stack.
                    await self._cleanup_stack_best_effort(
                        docker_service, project, pr_number
                    )
                if stage == "up" and record is not None:
                    # `up` already replaced the previously served
                    # containers, so there is no last good preview left.
                    record.served_sha = None
                last_good_sha = record.served_sha if record is not None else None
                last_good_url = record.url if last_good_sha else None
                if db is not None and record is not None:
                    record.status = "failed"
                    record.failure_reason = reason
                    record.log_tail = log_tail
                    await db.commit()
                await self._notify(
                    "failed",
                    self.notifier.failed(
                        ctx,
                        reason,
                        log_tail,
                        last_good_url=last_good_url,
                        last_good_sha=last_good_sha,
                    ),
                )
                if db is not None:
                    await db.commit()
                if isinstance(exc, AdmissionRefusedError):
                    metrics.BUILDS.labels(result="refused").inc()
                    return {"status": "refused", "message": reason}
                metrics.BUILDS.labels(result="failed").inc()
                metrics.BUILD_SECONDS.observe(time.monotonic() - started)
                return {"status": "failed", "message": "Preview creation failed"}

            except Exception:
                logger.exception(
                    "Unexpected error creating preview for pr=%d", pr_number
                )
                if stage in ("build", "up") and not was_serving:
                    await self._cleanup_stack_best_effort(
                        docker_service, project, pr_number
                    )
                metrics.BUILDS.labels(result="failed").inc()
                metrics.BUILD_SECONDS.observe(time.monotonic() - started)
                raise

            duration = time.monotonic() - started
            metrics.BUILDS.labels(result="ready").inc()
            metrics.BUILD_SECONDS.observe(duration)
            # Persist + COMMIT before notifying GitHub (R5).
            if db is not None and record is not None:
                record.status = "running"
                record.served_sha = commit_sha
                record.url = url
                record.stack = True
                record.container_id = None
                record.image_tag = None
                record.failure_reason = None
                record.log_tail = None
                await db.commit()
            logger.info(
                "Preview ready for pr=%d repo=%s at %s (%.1fs)",
                pr_number,
                full_repo,
                url,
                duration,
            )
            await self._notify("ready", self.notifier.ready(ctx, url, duration))
            if db is not None:
                await db.commit()
            return {"status": "created", "preview_url": url, "container_id": None}

    async def teardown_preview(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        docker_service: Any | None = None,
        reason: str = "closed",
    ) -> dict[str, str]:
        """Tear down a preview environment.

        ``reason`` labels ``ephemeral_teardowns_total`` (job reason: closed, ttl,
        orphan, admin, installation).

        ``compose down -v --rmi local --remove-orphans`` for the current
        and legacy project names, a label sweep for leftovers (only
        containers proving ownership via ``ephemeral.managed``/``repo``/
        ``pr`` labels), rows left by pre-V2 releases (one container,
        ``stack`` false; the current pipeline only creates compose
        projects) via ``stop_container``, then ``notifier.removed`` and
        the DB row is deleted.
        """
        from app.services.docker import DockerService, DockerServiceError

        if docker_service is None:
            docker_service = DockerService(db_session=None)

        full_repo = f"{owner}/{repo}"

        # Serialize against create_preview for the same (repo, pr).
        lock = await _get_preview_lock(full_repo, pr_number)
        async with lock:
            try:
                if docker_service._db is not None:
                    record = await docker_service.get_preview_by_pr(
                        pr_number, full_repo
                    )
                else:
                    record = None

                legacy_single = (
                    record is not None
                    and bool(record.container_id)
                    and not bool(getattr(record, "stack", False))
                )
                if not legacy_single:
                    failures = await self._compose_down_all(
                        docker_service, full_repo, pr_number
                    )
                    if record is not None and failures:
                        # Keep the row so a later event can retry.
                        raise DockerServiceError(
                            f"compose down failed for {failures} project(s)"
                        )
                else:
                    await docker_service.stop_container(record.container_id)

                removed = 0
                try:
                    removed = await docker_service.remove_labeled_previews(
                        full_repo, pr_number
                    )
                except Exception:  # noqa: BLE001 - best-effort fallback
                    logger.warning(
                        "Label-based preview cleanup failed for repo=%s pr=%d",
                        full_repo,
                        pr_number,
                        exc_info=True,
                    )

                if record is not None or removed:
                    ctx = NotifyContext(
                        owner,
                        repo,
                        pr_number,
                        (
                            getattr(record, "served_sha", None)
                            or getattr(record, "commit_sha", "")
                        )
                        if record is not None
                        else "",
                        record,
                    )
                    await self._notify("removed", self.notifier.removed(ctx))

                if docker_service._db is not None:
                    await docker_service.delete_preview_record(pr_number, full_repo)

                metrics.TEARDOWNS.labels(reason=reason).inc()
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

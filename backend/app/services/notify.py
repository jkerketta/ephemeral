"""PR feedback contract (plan §1.11).

The pipeline reports lifecycle transitions ONLY through a
``PreviewNotifier``; it never calls comment/status APIs directly.
Implementations must be best-effort: they log and swallow every error
(provisioning is never rolled back because GitHub was unreachable).

``NotifyContext.record`` is the live ``PreviewEnvironment`` row (or None
when there is no DB session); notifiers may set ``record.comment_id`` /
``record.deployment_id`` and the pipeline commits afterwards.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

logger = logging.getLogger(__name__)


@dataclass
class NotifyContext:
    owner: str
    repo: str
    pr_number: int
    sha: str
    record: Any | None = None  # PreviewEnvironment


class PreviewNotifier(Protocol):
    async def building(self, ctx: NotifyContext) -> None: ...

    async def ready(
        self, ctx: NotifyContext, url: str, duration_s: float | None = None
    ) -> None: ...

    async def failed(
        self,
        ctx: NotifyContext,
        reason: str,
        log_tail: str | None = None,
        last_good_url: str | None = None,
        last_good_sha: str | None = None,
    ) -> None: ...

    async def removed(self, ctx: NotifyContext) -> None: ...


class LegacyNotifier:
    """Phase-A behavior: one new comment per outcome + commit status.

    Placeholder until the sticky-comment notifier (task B4) replaces it.
    """

    def __init__(self, github: Any) -> None:
        self._gh = github

    async def _safe(self, what: str, coro: Any) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001 - best-effort by contract
            logger.warning("Notification failed: %s", what, exc_info=True)

    async def building(self, ctx: NotifyContext) -> None:
        return None

    async def ready(
        self, ctx: NotifyContext, url: str, duration_s: float | None = None
    ) -> None:
        await self._safe(
            "status",
            self._gh.create_commit_status(
                ctx.owner, ctx.repo, ctx.sha, "success",
                f"Preview ready at {url}", target_url=url,
            ),
        )
        await self._safe(
            "comment",
            self._gh.post_pr_comment(
                ctx.owner, ctx.repo, ctx.pr_number,
                f"🚀 **Preview environment ready!**\n\n🔗 {url}",
            ),
        )

    async def failed(
        self,
        ctx: NotifyContext,
        reason: str,
        log_tail: str | None = None,
        last_good_url: str | None = None,
        last_good_sha: str | None = None,
    ) -> None:
        await self._safe(
            "status",
            self._gh.create_commit_status(
                ctx.owner, ctx.repo, ctx.sha, "failure", "Preview creation failed"
            ),
        )
        await self._safe(
            "comment",
            self._gh.post_pr_comment(
                ctx.owner, ctx.repo, ctx.pr_number,
                "⚠️ **Preview environment creation failed.**\n\n"
                f"**Reason:** {reason}",
            ),
        )

    async def removed(self, ctx: NotifyContext) -> None:
        return None


# --------------------------------------------------------------------------
# Sticky notifier (task B4)
# --------------------------------------------------------------------------

MARKER = "<!-- ephemeral:preview:v1 -->"
STATUS_CONTEXT = "ephemeral/preview"
_MAX_BODY = 60_000
_MAX_DESC = 140
_FENCE_SAFE = "ʼʼʼ"


def _sha7(sha: str | None) -> str:
    return (sha or "")[:7]


def _trunc(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _duration(duration_s: float | None) -> str:
    if duration_s is None:
        return ""
    total = int(round(duration_s))
    return f" · built in {total // 60}m{total % 60:02d}s"


def build_building_body(
    sha: str, url: str | None = None, served_sha: str | None = None
) -> str:
    lines = [
        MARKER,
        f"### 🟡 Preview building · `{_sha7(sha)}`",
        "",
        "This comment updates automatically.",
    ]
    if url and served_sha:
        lines += ["", f"Current preview (`{_sha7(served_sha)}`): {url}"]
    return "\n".join(lines)


def build_ready_body(sha: str, url: str, duration_s: float | None = None) -> str:
    return "\n".join(
        [
            MARKER,
            f"### ✅ Preview ready · `{_sha7(sha)}`{_duration(duration_s)}",
            "",
            f"🔗 {url}",
            "",
            "<sub>Updates on every push · removed when the PR closes</sub>",
        ]
    )


def build_failed_body(
    sha: str,
    reason: str,
    log_tail: str | None = None,
    last_good_url: str | None = None,
    last_good_sha: str | None = None,
) -> str:
    tail = (log_tail or "").replace("```", _FENCE_SAFE)
    suffix = ""
    if last_good_url:
        suffix = (
            f"\n\nLast good preview still live: {last_good_url} "
            f"(`{_sha7(last_good_sha)}`)"
        )
    head = "\n".join(
        [
            MARKER,
            f"### ❌ Preview failed · `{_sha7(sha)}`",
            "",
            f"**Reason:** {reason}",
        ]
    )

    def assemble(t: str) -> str:
        details = ""
        if t:
            details = (
                "\n\n<details><summary>Last log lines</summary>\n\n"
                f"```text\n{t}\n```\n\n</details>"
            )
        return head + details + suffix

    body = assemble(tail)
    if len(body) >= _MAX_BODY:
        room = _MAX_BODY - 1000 - len(head) - len(suffix)
        tail = ("…(truncated)\n" + tail[-room:]) if room > 0 and tail else ""
        body = assemble(tail)
    return body[: _MAX_BODY - 1]


def build_removed_body() -> str:
    return "\n".join(
        [
            MARKER,
            "### 🗑️ Preview removed",
            "",
            "The PR was closed; all containers, volumes and images were deleted.",
        ]
    )


class StickyNotifier:
    """One updating PR comment + commit status + deployment per PR."""

    def __init__(self, github: Any) -> None:
        self._gh = github
        self._deploy_warned = False

    # -- low-level HTTP ----------------------------------------------------
    async def _api(
        self,
        ctx: NotifyContext,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
    ) -> Any:
        import httpx

        from app.services.github import GitHubAPIError

        base = self._gh._settings.github_api_base_url

        async def send(token: str) -> Any:
            async with httpx.AsyncClient() as client:
                response = await client.request(
                    method,
                    f"{base}{path}",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                    json=json,
                    params=params,
                )
            if response.status_code not in (200, 201):
                raise GitHubAPIError(
                    f"{method} {path} failed: {response.status_code} "
                    f"{response.text[:200]}",
                    status_code=response.status_code,
                )
            return response.json()

        return await self._gh._call_with_fresh_token_on_401(
            ctx.owner, ctx.repo, send
        )

    # -- comment -----------------------------------------------------------
    async def _find_comment_id(self, ctx: NotifyContext) -> int | None:
        rec = ctx.record
        if rec is not None and getattr(rec, "comment_id", None):
            return rec.comment_id
        path = f"/repos/{ctx.owner}/{ctx.repo}/issues/{ctx.pr_number}/comments"
        for page in range(1, 11):
            items = await self._api(
                ctx, "GET", path, params={"per_page": 100, "page": page}
            )
            for item in items:
                if (item.get("body") or "").startswith(MARKER):
                    return item["id"]
            if len(items) < 100:
                break
        return None

    async def _upsert_comment(self, ctx: NotifyContext, body: str) -> None:
        from app.services.github import GitHubAPIError

        cid = await self._find_comment_id(ctx)
        if cid is not None:
            try:
                await self._api(
                    ctx,
                    "PATCH",
                    f"/repos/{ctx.owner}/{ctx.repo}/issues/comments/{cid}",
                    json={"body": body},
                )
                if ctx.record is not None:
                    ctx.record.comment_id = cid
                return
            except GitHubAPIError as exc:
                if exc.status_code != 404:
                    raise
        created = await self._api(
            ctx,
            "POST",
            f"/repos/{ctx.owner}/{ctx.repo}/issues/{ctx.pr_number}/comments",
            json={"body": body},
        )
        if ctx.record is not None:
            ctx.record.comment_id = created["id"]

    # -- status ------------------------------------------------------------
    async def _set_status(
        self,
        ctx: NotifyContext,
        state: str,
        description: str,
        target_url: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "state": state,
            "context": STATUS_CONTEXT,
            "description": _trunc(description, _MAX_DESC),
        }
        if target_url:
            payload["target_url"] = target_url
        await self._api(
            ctx,
            "POST",
            f"/repos/{ctx.owner}/{ctx.repo}/statuses/{ctx.sha}",
            json=payload,
        )

    # -- deployment --------------------------------------------------------
    async def _create_deployment(self, ctx: NotifyContext) -> int:
        data = await self._api(
            ctx,
            "POST",
            f"/repos/{ctx.owner}/{ctx.repo}/deployments",
            json={
                "ref": ctx.sha,
                "environment": f"preview/pr-{ctx.pr_number}",
                "auto_merge": False,
                "required_contexts": [],
                "transient_environment": True,
                "production_environment": False,
                "description": "Ephemeral preview",
            },
        )
        dep_id = data["id"]
        if ctx.record is not None:
            ctx.record.deployment_id = dep_id
        return dep_id

    async def _deployment_status(
        self,
        ctx: NotifyContext,
        state: str,
        *,
        create_new: bool = False,
        description: str | None = None,
        environment_url: str | None = None,
    ) -> None:
        dep_id = None
        if not create_new and ctx.record is not None:
            dep_id = getattr(ctx.record, "deployment_id", None)
        if dep_id is None:
            dep_id = await self._create_deployment(ctx)
        payload: dict[str, Any] = {"state": state}
        if description:
            payload["description"] = _trunc(description, _MAX_DESC)
        if environment_url:
            payload["environment_url"] = environment_url
        if state == "success":
            payload["auto_inactive"] = True
        await self._api(
            ctx,
            "POST",
            f"/repos/{ctx.owner}/{ctx.repo}/deployments/{dep_id}/statuses",
            json=payload,
        )

    # -- guards ------------------------------------------------------------
    async def _safe(
        self, what: str, coro: Any, *, deployment: bool = False
    ) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001 - best-effort by contract
            if deployment:
                if self._deploy_warned:
                    logger.debug("Deployment notification failed", exc_info=True)
                    return
                self._deploy_warned = True
            logger.warning("Notification failed: %s", what, exc_info=True)

    # -- public API --------------------------------------------------------
    async def building(self, ctx: NotifyContext) -> None:
        rec = ctx.record
        body = build_building_body(
            ctx.sha,
            getattr(rec, "url", None) if rec is not None else None,
            getattr(rec, "served_sha", None) if rec is not None else None,
        )
        await self._safe("comment", self._upsert_comment(ctx, body))
        await self._safe(
            "status", self._set_status(ctx, "pending", "Building preview")
        )
        await self._safe(
            "deployment",
            self._deployment_status(ctx, "in_progress", create_new=True),
            deployment=True,
        )

    async def ready(
        self, ctx: NotifyContext, url: str, duration_s: float | None = None
    ) -> None:
        await self._safe(
            "comment",
            self._upsert_comment(ctx, build_ready_body(ctx.sha, url, duration_s)),
        )
        await self._safe(
            "status",
            self._set_status(ctx, "success", "Preview ready", target_url=url),
        )
        await self._safe(
            "deployment",
            self._deployment_status(ctx, "success", environment_url=url),
            deployment=True,
        )

    async def failed(
        self,
        ctx: NotifyContext,
        reason: str,
        log_tail: str | None = None,
        last_good_url: str | None = None,
        last_good_sha: str | None = None,
    ) -> None:
        body = build_failed_body(
            ctx.sha, reason, log_tail, last_good_url, last_good_sha
        )
        await self._safe("comment", self._upsert_comment(ctx, body))
        await self._safe("status", self._set_status(ctx, "failure", reason))
        await self._safe(
            "deployment",
            self._deployment_status(ctx, "failure", description=reason),
            deployment=True,
        )

    async def removed(self, ctx: NotifyContext) -> None:
        await self._safe("comment", self._upsert_comment(ctx, build_removed_body()))
        await self._safe(
            "deployment", self._deployment_status(ctx, "inactive"), deployment=True
        )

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

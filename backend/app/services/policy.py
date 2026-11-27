"""Trust policy for pull_request events (plan §1.4, §1.6; fixes S6, S7).

``evaluate`` is a pure function from a parsed webhook event plus settings
to a :class:`Decision`. The one input it cannot know offline — whether
the person who added the fork label may authorize a build — is flagged
via ``Decision.check_maintainer`` and resolved by the caller with
:func:`is_maintainer`.

That webhook-time check is a cheap early filter only. The authoritative
gate is :func:`build_authorization_refusal`, run by the pipeline before
every build (W2.4): a label outlives the event that added it, so each
build re-derives who added it from the issue events API.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from app.config import Settings
from app.schemas import WebhookEvent

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.github import GitHubService

logger = logging.getLogger(__name__)

BUILD_ACTIONS = frozenset({"opened", "reopened", "synchronize", "ready_for_review"})
FORK_POLICIES = frozenset({"deny", "label", "allow"})
# Repository roles allowed to authorize a fork build via the label.
MAINTAINER_PERMISSIONS = frozenset({"admin", "maintain", "write"})

INSECURE_EXPOSURE_WARNING = (
    "previews are publicly reachable; set EPHEMERAL_PREVIEW_BASIC_AUTH or "
    "protect *.domain with Cloudflare Access"
)


@dataclass(frozen=True)
class Decision:
    """What to do with a pull_request event.

    ``check_maintainer``: only build when the event sender has write (or
    higher) access to the base repo — set for fork-label authorizations.
    """

    build: bool = False
    destroy: bool = False
    reason: str = ""
    check_maintainer: bool = False


def _ignore(reason: str) -> Decision:
    return Decision(reason=reason)


def repo_allowed(full_name: str, settings: Settings) -> bool:
    """Apply the owner/repo allowlists (repos win over owners)."""
    name = full_name.strip().lower()
    repos = settings.allowed_repos_set
    if repos:
        return name in repos
    owners = settings.allowed_owners_set
    if owners:
        return name.split("/", 1)[0] in owners
    return True


def fork_policy(settings: Settings) -> str:
    """The effective fork policy; unknown values fail closed to ``deny``."""
    mode = (settings.fork_prs or "").strip().lower()
    if mode in FORK_POLICIES:
        return mode
    logger.warning(
        "EPHEMERAL_FORK_PRS=%r is not one of %s; treating fork PRs as 'deny'",
        settings.fork_prs,
        sorted(FORK_POLICIES),
    )
    return "deny"


def _same_label(a: str | None, b: str) -> bool:
    return a is not None and a.strip().casefold() == b.strip().casefold()


def evaluate(event: WebhookEvent, settings: Settings) -> Decision:
    """Decide whether a pull_request event builds, destroys or is ignored."""
    action = event.action or ""
    repo = event.repository_full_name or ""
    if not repo or not event.pr_number:
        return _ignore("missing repository or PR number")

    if not repo_allowed(repo, settings):
        logger.info(
            "Ignoring PR event for repo=%s: not in EPHEMERAL_ALLOWED_REPOS/"
            "EPHEMERAL_ALLOWED_OWNERS",
            repo,
        )
        return _ignore(f"repository {repo} is not allowlisted")

    if action == "closed":
        return Decision(destroy=True, reason="pull request closed")

    if action == "converted_to_draft":
        if settings.skip_drafts:
            return Decision(destroy=True, reason="converted to draft")
        return _ignore("converted to draft (drafts are previewed)")

    fork_label = settings.fork_label
    is_label_event = action in ("labeled", "unlabeled")
    if is_label_event and not _same_label(event.label, fork_label):
        return _ignore(f"label {event.label!r} is not the fork label")
    if action not in BUILD_ACTIONS and not is_label_event:
        return _ignore(f"unhandled PR action: {action}")

    mode = fork_policy(settings) if event.is_fork else "same-repo"

    if action == "unlabeled":
        if event.is_fork and mode != "allow":
            return Decision(destroy=True, reason="fork label removed")
        return _ignore("fork label removed from a PR that does not need it")

    if event.draft and settings.skip_drafts:
        return _ignore("draft PR (EPHEMERAL_SKIP_DRAFTS=true)")

    if action == "labeled":
        if event.is_fork and mode == "label":
            return Decision(
                build=True,
                reason="fork label added",
                check_maintainer=True,
            )
        return _ignore("fork label added to a PR that does not need it")

    # opened / reopened / synchronize / ready_for_review
    if mode == "deny":
        return _ignore("fork PRs are denied (EPHEMERAL_FORK_PRS)")
    if mode == "label" and not any(
        _same_label(label, fork_label) for label in event.labels
    ):
        return _ignore(
            f"fork PR without the {fork_label!r} label (EPHEMERAL_FORK_PRS=label)"
        )
    return Decision(build=True, reason=f"{action} ({mode})")


async def is_maintainer(
    github: "GitHubService", owner: str, repo: str, login: str | None
) -> bool:
    """True when ``login`` has admin/maintain/write access to the repo.

    Any API failure (including 404 for non-collaborators and bots) is a
    "no": a fork build is authorized only on positive evidence.
    """
    if not login:
        return False
    from app.services.github import GitHubAPIError

    async def send(token: str) -> dict[str, Any]:
        url = (
            f"{github._settings.github_api_base_url}"
            f"/repos/{owner}/{repo}/collaborators/{login}/permission"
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
                f"permission lookup failed: {response.status_code}",
                status_code=response.status_code,
            )
        return response.json()

    try:
        data = await github._call_with_fresh_token_on_401(owner, repo, send)
    except Exception:  # noqa: BLE001 - fail closed on any error
        logger.warning(
            "Could not verify %s's permission on %s/%s; not authorizing "
            "the fork build",
            login,
            owner,
            repo,
            exc_info=True,
        )
        return False
    if not isinstance(data, dict):
        return False
    roles = {
        str(data.get("permission") or "").lower(),
        str(data.get("role_name") or "").lower(),
    }
    return bool(roles & MAINTAINER_PERMISSIONS)


def pr_is_fork(pr: Any, owner: str, repo: str) -> bool:
    """True unless the PR's head repo is the base repo (``owner/repo``).

    A missing/null ``head.repo`` (deleted fork) counts as a fork.
    """
    head = pr.get("head") if isinstance(pr, dict) else None
    head_repo = head.get("repo") if isinstance(head, dict) else None
    name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    return not isinstance(name, str) or name.lower() != f"{owner}/{repo}".lower()


def latest_label_event(
    events: list[dict[str, Any]], label: str
) -> dict[str, Any] | None:
    """The newest ``labeled``/``unlabeled`` event for ``label``, or None.

    Events are ordered by ``(created_at, id)`` rather than trusting the
    API's page order, so a removal can never hide behind an older add.
    """
    matching = [
        (index, event)
        for index, event in enumerate(events)
        if isinstance(event, dict)
        and event.get("event") in ("labeled", "unlabeled")
        and isinstance(event.get("label"), dict)
        and _same_label(event["label"].get("name"), label)
    ]
    if not matching:
        return None

    def order(item: tuple[int, dict[str, Any]]) -> tuple[str, int, int]:
        index, event = item
        raw_id = event.get("id")
        event_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else 0
        return (str(event.get("created_at") or ""), event_id, index)

    return max(matching, key=order)[1]


def _waiting(label: str, detail: str = "") -> str:
    reason = f"waiting for a maintainer to apply the '{label}' label"
    return f"{reason} ({detail})" if detail else reason


@dataclass(frozen=True)
class BuildAuthorization:
    """Outcome of the build-time check: ``refusal`` (None = build) and
    whether the PR comes from a fork. ``is_fork`` is True whenever the
    origin could not be established (fail closed, H4)."""

    refusal: str | None
    is_fork: bool = True


def _on_server_allowlist(owner: str, repo: str, settings: Settings) -> bool:
    name = f"{owner}/{repo}".lower()
    return (
        name in settings.compose_trusted_repos_set
        or name in settings.harden_optout_repos_set
    )


async def build_authorization(
    github: "GitHubService",
    owner: str,
    repo: str,
    pr_number: int,
    settings: Settings,
) -> BuildAuthorization:
    """Build-time fork re-check (W2.4) plus the PR's origin (H4).

    Authoritative over the webhook-time check: a label survives pushes,
    so every build re-verifies, from the issue events API, that the
    newest ``labeled`` event for the fork label (with no later
    ``unlabeled``) was made by someone with write/maintain/admin access.
    Fails closed on any API error. ``EPHEMERAL_FORK_PRS=allow`` skips the
    label check; the origin is then looked up only when the repo is on a
    server allowlist (the only consumer of ``is_fork``), and a failed
    lookup means "fork" without refusing the build.
    """
    mode = fork_policy(settings)
    if mode == "allow":
        if not _on_server_allowlist(owner, repo, settings):
            return BuildAuthorization(None, True)
        try:
            pr = await github.get_pr_details(owner, repo, pr_number)
        except Exception:  # noqa: BLE001 - unknown origin = fork
            logger.warning(
                "PR %s/%s#%d origin lookup failed; treating it as a fork",
                owner, repo, pr_number, exc_info=True,
            )
            return BuildAuthorization(None, True)
        return BuildAuthorization(None, pr_is_fork(pr, owner, repo))
    label = settings.fork_label
    try:
        pr = await github.get_pr_details(owner, repo, pr_number)
    except Exception:  # noqa: BLE001 - fail closed on any error
        logger.warning(
            "Build-time trust check: PR %s/%s#%d lookup failed; not building",
            owner, repo, pr_number, exc_info=True,
        )
        return BuildAuthorization(
            "could not verify the pull request's origin (GitHub API error); "
            "preview not built, push again to retry"
        )
    if not pr_is_fork(pr, owner, repo):
        return BuildAuthorization(None, False)
    return BuildAuthorization(
        await _fork_refusal(github, owner, repo, pr_number, pr, mode, label)
    )


async def build_authorization_refusal(
    github: "GitHubService",
    owner: str,
    repo: str,
    pr_number: int,
    settings: Settings,
) -> str | None:
    """``build_authorization(...).refusal``; None means the build may proceed."""
    return (await build_authorization(github, owner, repo, pr_number, settings)).refusal


async def _fork_refusal(
    github: "GitHubService",
    owner: str,
    repo: str,
    pr_number: int,
    pr: dict[str, Any],
    mode: str,
    label: str,
) -> str | None:
    """Fork PR: refusal reason under ``deny``/``label``, or None."""
    if mode == "deny":
        return "fork PRs are not previewed on this server (EPHEMERAL_FORK_PRS=deny)"
    current = [
        entry.get("name")
        for entry in (pr.get("labels") or [])
        if isinstance(entry, dict)
    ]
    if not any(_same_label(name, label) for name in current):
        return _waiting(label)
    try:
        events = await github.get_issue_events(owner, repo, pr_number)
    except Exception:  # noqa: BLE001 - fail closed on any error
        logger.warning(
            "Build-time trust check: issue events for %s/%s#%d unavailable; "
            "not building",
            owner, repo, pr_number, exc_info=True,
        )
        return _waiting(label, "could not verify who added it: GitHub API error")
    event = latest_label_event(events, label)
    if event is None or event.get("event") != "labeled":
        return _waiting(label)
    actor = event.get("actor")
    login = actor.get("login") if isinstance(actor, dict) else None
    if not isinstance(login, str) or not login:
        return _waiting(label, "the account that added it no longer exists")
    if not await is_maintainer(github, owner, repo, login):
        logger.info(
            "Fork label on %s/%s#%d was added by %s, who lacks write access; "
            "not building",
            owner, repo, pr_number, login,
        )
        return _waiting(label, f"it was added by {login}, who lacks write access")
    return None


def warn_insecure_exposure(settings: Settings) -> bool:
    """Log a WARNING when previews are public and unauthenticated.

    Returns True when the warning was emitted. Callers log it once.
    """
    from app.services.ingress import ingress_mode

    try:
        mode = ingress_mode(settings)
    except ValueError as exc:
        logger.error("%s", exc)
        return False
    if mode == "local" or settings.preview_basic_auth.strip():
        return False
    logger.warning("EPHEMERAL_INGRESS=%s: %s", mode, INSECURE_EXPOSURE_WARNING)
    return True

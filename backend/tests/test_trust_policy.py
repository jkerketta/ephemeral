"""Trust policy (S6) and preview exposure warning (S7).

Table-driven over the §1.4/§1.6 rules, plus parsing of the new event
fields, maintainer lookup, and webhook routing by Decision.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import Settings
from app.routers import webhook
from app.routers.webhook import handle_pull_request, parse_webhook_event
from app.schemas import WebhookEvent
from app.services import policy
from app.services.github import GitHubAPIError
from app.services.policy import Decision, evaluate, is_maintainer

LABEL = "ephemeral:preview"


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "allowed_owners": "",
        "allowed_repos": "",
        "fork_prs": "label",
        "fork_label": LABEL,
        "skip_drafts": True,
        "ingress": "local",
        "preview_basic_auth": "",
    }
    base.update(overrides)
    return Settings(**base)


def _event(action: str, **fields: Any) -> WebhookEvent:
    data: dict[str, Any] = {
        "event_type": "pull_request",
        "action": action,
        "repository_full_name": "acme/web",
        "pr_number": 7,
        "branch": "feat",
        "commit_sha": "abc",
    }
    data.update(fields)
    return WebhookEvent(**data)


BUILD, DESTROY, IGNORE, MAINT = "build", "destroy", "ignore", "maintainer"


def _outcome(decision: Decision) -> str:
    assert not (decision.build and decision.destroy)
    assert decision.reason
    if decision.build:
        return MAINT if decision.check_maintainer else BUILD
    return DESTROY if decision.destroy else IGNORE


CASES = [
    # (id, action, event fields, settings overrides, expected)
    # --- same-repo actions ---
    ("opened", "opened", {}, {}, BUILD),
    ("reopened", "reopened", {}, {}, BUILD),
    ("synchronize", "synchronize", {}, {}, BUILD),
    ("ready_for_review", "ready_for_review", {}, {}, BUILD),
    ("closed", "closed", {}, {}, DESTROY),
    ("edited-ignored", "edited", {}, {}, IGNORE),
    ("assigned-ignored", "assigned", {}, {}, IGNORE),
    # --- drafts ---
    ("draft-opened-skipped", "opened", {"draft": True}, {}, IGNORE),
    ("draft-sync-skipped", "synchronize", {"draft": True}, {}, IGNORE),
    ("draft-built-when-allowed", "opened", {"draft": True}, {"skip_drafts": False}, BUILD),
    ("to-draft-destroys", "converted_to_draft", {"draft": True}, {}, DESTROY),
    ("to-draft-kept", "converted_to_draft", {"draft": True}, {"skip_drafts": False}, IGNORE),
    ("draft-closed-destroys", "closed", {"draft": True}, {}, DESTROY),
    # --- allowlists ---
    ("owner-allowed", "opened", {}, {"allowed_owners": "ACME,other"}, BUILD),
    ("owner-denied", "opened", {}, {"allowed_owners": "other"}, IGNORE),
    ("owner-denied-close", "closed", {}, {"allowed_owners": "other"}, IGNORE),
    ("repo-allowed", "opened", {}, {"allowed_repos": "Acme/Web"}, BUILD),
    ("repo-denied", "opened", {}, {"allowed_repos": "acme/api"}, IGNORE),
    ("repos-win-over-owners", "opened", {}, {"allowed_repos": "x/y", "allowed_owners": "acme"}, IGNORE),
    # --- forks: label policy (default) ---
    ("fork-no-label", "opened", {"is_fork": True}, {}, IGNORE),
    ("fork-with-label", "opened", {"is_fork": True, "labels": [LABEL]}, {}, BUILD),
    ("fork-label-case", "synchronize", {"is_fork": True, "labels": ["Ephemeral:Preview"]}, {}, BUILD),
    ("fork-other-label", "opened", {"is_fork": True, "labels": ["bug"]}, {}, IGNORE),
    ("fork-labeled", "labeled", {"is_fork": True, "label": LABEL, "labels": [LABEL]}, {}, MAINT),
    ("fork-labeled-draft", "labeled", {"is_fork": True, "label": LABEL, "draft": True}, {}, IGNORE),
    ("fork-labeled-other", "labeled", {"is_fork": True, "label": "bug"}, {}, IGNORE),
    ("fork-unlabeled", "unlabeled", {"is_fork": True, "label": LABEL}, {}, DESTROY),
    ("fork-unlabeled-other", "unlabeled", {"is_fork": True, "label": "bug"}, {}, IGNORE),
    ("fork-closed", "closed", {"is_fork": True}, {}, DESTROY),
    ("fork-labeled-no-label", "labeled", {"is_fork": True}, {}, IGNORE),
    # --- same-repo label events are irrelevant ---
    ("same-labeled", "labeled", {"label": LABEL}, {}, IGNORE),
    ("same-unlabeled", "unlabeled", {"label": LABEL}, {}, IGNORE),
    # --- forks: deny ---
    ("deny-opened", "opened", {"is_fork": True, "labels": [LABEL]}, {"fork_prs": "deny"}, IGNORE),
    ("deny-labeled", "labeled", {"is_fork": True, "label": LABEL}, {"fork_prs": "deny"}, IGNORE),
    ("deny-closed", "closed", {"is_fork": True}, {"fork_prs": "deny"}, DESTROY),
    ("deny-unlabeled", "unlabeled", {"is_fork": True, "label": LABEL}, {"fork_prs": "deny"}, DESTROY),
    ("deny-same-repo-builds", "opened", {}, {"fork_prs": "deny"}, BUILD),
    # --- forks: allow ---
    ("allow-opened", "opened", {"is_fork": True}, {"fork_prs": "allow"}, BUILD),
    ("allow-sync", "synchronize", {"is_fork": True}, {"fork_prs": " Allow "}, BUILD),
    ("allow-draft", "opened", {"is_fork": True, "draft": True}, {"fork_prs": "allow"}, IGNORE),
    ("allow-labeled", "labeled", {"is_fork": True, "label": LABEL}, {"fork_prs": "allow"}, IGNORE),
    ("allow-unlabeled", "unlabeled", {"is_fork": True, "label": LABEL}, {"fork_prs": "allow"}, IGNORE),
    # --- forks: unknown policy fails closed ---
    ("typo-opened", "opened", {"is_fork": True, "labels": [LABEL]}, {"fork_prs": "alow"}, IGNORE),
    ("typo-labeled", "labeled", {"is_fork": True, "label": LABEL}, {"fork_prs": "alow"}, IGNORE),
    ("typo-closed", "closed", {"is_fork": True}, {"fork_prs": "alow"}, DESTROY),
    # --- custom fork label ---
    ("custom-label", "opened", {"is_fork": True, "labels": ["ok-to-preview"]}, {"fork_label": "ok-to-preview"}, BUILD),
    ("custom-label-default-ignored", "opened", {"is_fork": True, "labels": [LABEL]}, {"fork_label": "ok-to-preview"}, IGNORE),
]


@pytest.mark.parametrize(
    ("action", "fields", "overrides", "expected"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_policy_table(
    action: str, fields: dict, overrides: dict, expected: str
) -> None:
    decision = evaluate(_event(action, **fields), _settings(**overrides))
    assert _outcome(decision) == expected, decision


def test_missing_repo_or_pr_is_ignored() -> None:
    assert _outcome(evaluate(_event("opened", pr_number=None), _settings())) == IGNORE
    assert (
        _outcome(evaluate(_event("opened", repository_full_name=None), _settings()))
        == IGNORE
    )


def test_unknown_fork_policy_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.services.policy"):
        evaluate(_event("opened", is_fork=True), _settings(fork_prs="yes"))
    assert "treating fork PRs as 'deny'" in caplog.text


def test_not_allowlisted_logs_info(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="app.services.policy"):
        evaluate(_event("opened"), _settings(allowed_owners="other"))
    assert "acme/web" in caplog.text


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _pr_payload(**pr: Any) -> dict[str, Any]:
    pull_request = {
        "number": 9,
        "draft": False,
        "labels": [],
        "head": {"ref": "f", "sha": "s", "repo": {"full_name": "acme/web"}},
    }
    pull_request.update(pr)
    return {
        "action": "opened",
        "pull_request": pull_request,
        "repository": {"full_name": "acme/web"},
        "sender": {"login": "alice"},
    }


class TestParsing:
    def test_same_repo_pr(self) -> None:
        event = parse_webhook_event("pull_request", _pr_payload())
        assert event.is_fork is False
        assert event.draft is False
        assert event.labels == []
        assert event.label is None
        assert event.sender_login == "alice"

    def test_same_repo_is_case_insensitive(self) -> None:
        payload = _pr_payload(
            head={"ref": "f", "sha": "s", "repo": {"full_name": "ACME/Web"}}
        )
        assert parse_webhook_event("pull_request", payload).is_fork is False

    def test_fork_pr(self) -> None:
        payload = _pr_payload(
            head={"ref": "f", "sha": "s", "repo": {"full_name": "mallory/web"}}
        )
        assert parse_webhook_event("pull_request", payload).is_fork is True

    def test_deleted_fork_is_a_fork(self) -> None:
        payload = _pr_payload(head={"ref": "f", "sha": "s", "repo": None})
        assert parse_webhook_event("pull_request", payload).is_fork is True

    def test_missing_head_repo_fails_closed(self) -> None:
        payload = _pr_payload(head={"ref": "f", "sha": "s"})
        assert parse_webhook_event("pull_request", payload).is_fork is True

    def test_draft_labels_and_label(self) -> None:
        payload = _pr_payload(
            draft=True,
            labels=[{"name": LABEL}, {"name": "bug"}, {"bogus": 1}, "junk"],
        )
        payload["action"] = "labeled"
        payload["label"] = {"name": LABEL}
        event = parse_webhook_event("pull_request", payload)
        assert event.draft is True
        assert event.labels == [LABEL, "bug"]
        assert event.label == LABEL

    def test_malformed_sender_and_label(self) -> None:
        payload = _pr_payload()
        payload["sender"] = "nope"
        payload["label"] = {"name": 5}
        event = parse_webhook_event("pull_request", payload)
        assert event.sender_login is None
        assert event.label is None

    def test_non_pr_events_keep_defaults(self) -> None:
        event = parse_webhook_event("installation", {"action": "created"})
        assert event.is_fork is False
        assert event.labels == []


# ---------------------------------------------------------------------------
# is_maintainer
# ---------------------------------------------------------------------------


def _github_with_response(response: Any) -> MagicMock:
    """A GitHubService stand-in whose token wrapper runs ``send`` once."""
    github = MagicMock()
    github._settings = _settings(github_api_base_url="https://api.test")

    async def call(owner: str, repo: str, send: Any) -> Any:
        return await send("tok")

    github._call_with_fresh_token_on_401 = AsyncMock(side_effect=call)
    return github


class _FakeClient:
    def __init__(self, response: httpx.Response, seen: list[str]) -> None:
        self._response = response
        self._seen = seen

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def get(self, url: str, headers: dict[str, str]) -> httpx.Response:
        self._seen.append(url)
        assert headers["Authorization"] == "Bearer tok"
        return self._response


class TestIsMaintainer:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"permission": "admin"}, True),
            ({"permission": "write"}, True),
            ({"permission": "write", "role_name": "maintain"}, True),
            ({"permission": "read", "role_name": "triage"}, False),
            ({"permission": "read", "role_name": "read"}, False),
            ({"permission": "none"}, False),
            ({}, False),
        ],
    )
    async def test_permission_levels(self, body: dict, expected: bool) -> None:
        seen: list[str] = []
        response = httpx.Response(200, json=body)
        github = _github_with_response(response)
        with patch(
            "app.services.policy.httpx.AsyncClient",
            lambda: _FakeClient(response, seen),
        ):
            assert await is_maintainer(github, "acme", "web", "bob") is expected
        assert seen == ["https://api.test/repos/acme/web/collaborators/bob/permission"]

    @pytest.mark.asyncio
    async def test_non_200_is_false(self) -> None:
        response = httpx.Response(404, json={"message": "Not Found"})
        github = _github_with_response(response)
        with patch(
            "app.services.policy.httpx.AsyncClient",
            lambda: _FakeClient(response, []),
        ):
            assert await is_maintainer(github, "acme", "web", "bob") is False

    @pytest.mark.asyncio
    async def test_api_error_is_false(self) -> None:
        github = MagicMock()
        github._call_with_fresh_token_on_401 = AsyncMock(
            side_effect=GitHubAPIError("boom", status_code=403)
        )
        assert await is_maintainer(github, "acme", "web", "bob") is False

    @pytest.mark.asyncio
    async def test_non_dict_body_is_false(self) -> None:
        github = MagicMock()
        github._call_with_fresh_token_on_401 = AsyncMock(return_value=["x"])
        assert await is_maintainer(github, "acme", "web", "bob") is False

    @pytest.mark.asyncio
    async def test_missing_login_is_false_without_api_call(self) -> None:
        github = MagicMock()
        github._call_with_fresh_token_on_401 = AsyncMock()
        assert await is_maintainer(github, "acme", "web", None) is False
        github._call_with_fresh_token_on_401.assert_not_awaited()


# ---------------------------------------------------------------------------
# Webhook routing by Decision
# ---------------------------------------------------------------------------


@pytest.fixture
def stack() -> Any:
    github = MagicMock()
    github.create_preview = AsyncMock(return_value={"status": "created"})
    github.teardown_preview = AsyncMock(
        return_value={"status": "torn_down", "message": "removed"}
    )
    session = AsyncMock()
    session_ctx = MagicMock()
    session_ctx.return_value.__aenter__ = AsyncMock(return_value=session)
    session_ctx.return_value.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("app.routers.webhook.get_github_service", return_value=github),
        patch("app.routers.webhook.async_session", session_ctx),
        patch("app.routers.webhook.DockerService", return_value=MagicMock()),
    ):
        yield github


class TestRouting:
    @pytest.mark.asyncio
    async def test_synchronize_upserts_without_teardown(self, stack: Any) -> None:
        result = await handle_pull_request(_event("synchronize"))
        assert result["status"] == "created"
        stack.create_preview.assert_awaited_once()
        stack.teardown_preview.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["opened", "reopened", "ready_for_review"])
    async def test_build_actions_create(self, stack: Any, action: str) -> None:
        await handle_pull_request(_event(action))
        stack.create_preview.assert_awaited_once()
        args = stack.create_preview.call_args.args
        assert args[:5] == ("acme", "web", 7, "feat", "abc")
        stack.teardown_preview.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_converted_to_draft_destroys(self, stack: Any) -> None:
        result = await handle_pull_request(_event("converted_to_draft", draft=True))
        assert result == {"status": "torn_down", "message": "removed"}
        stack.teardown_preview.assert_awaited_once()
        stack.create_preview.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ignored_touches_nothing(self, stack: Any) -> None:
        result = await handle_pull_request(_event("opened", is_fork=True))
        assert result["status"] == "ignored"
        assert "label" in result["message"]
        stack.create_preview.assert_not_awaited()
        stack.teardown_preview.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fork_label_by_maintainer_builds(self, stack: Any) -> None:
        event = _event("labeled", is_fork=True, label=LABEL, sender_login="bob")
        with patch(
            "app.routers.webhook.is_maintainer", AsyncMock(return_value=True)
        ) as check:
            await handle_pull_request(event)
        check.assert_awaited_once_with(stack, "acme", "web", "bob")
        stack.create_preview.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fork_label_by_non_maintainer_ignored(self, stack: Any) -> None:
        event = _event("labeled", is_fork=True, label=LABEL, sender_login="eve")
        with patch(
            "app.routers.webhook.is_maintainer", AsyncMock(return_value=False)
        ):
            result = await handle_pull_request(event)
        assert result["status"] == "ignored"
        stack.create_preview.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fork_unlabeled_destroys(self, stack: Any) -> None:
        await handle_pull_request(_event("unlabeled", is_fork=True, label=LABEL))
        stack.teardown_preview.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_allowlist_blocks_build(
        self, stack: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.config import get_settings

        monkeypatch.setenv("EPHEMERAL_ALLOWED_OWNERS", "someone-else")
        get_settings.cache_clear()
        result = await handle_pull_request(_event("opened"))
        assert result["status"] == "ignored"
        stack.create_preview.assert_not_awaited()


# ---------------------------------------------------------------------------
# B6: public-exposure warning
# ---------------------------------------------------------------------------


class TestExposureWarning:
    @pytest.mark.parametrize(
        ("ingress", "auth", "warned"),
        [
            ("local", "", False),
            ("cloudflare-tunnel", "", True),
            ("acme", "", True),
            ("ACME", "  ", True),
            ("acme", "u:$2y$05$hash", False),
            ("cloudflare-tunnel", "u:$apr1$x", False),
        ],
    )
    def test_warns_only_when_public_and_unauthenticated(
        self,
        ingress: str,
        auth: str,
        warned: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        settings = _settings(ingress=ingress, preview_basic_auth=auth)
        with caplog.at_level(logging.WARNING, logger="app.services.policy"):
            assert policy.warn_insecure_exposure(settings) is warned
        assert (policy.INSECURE_EXPOSURE_WARNING in caplog.text) is warned

    def test_invalid_ingress_logs_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="app.services.policy"):
            assert policy.warn_insecure_exposure(_settings(ingress="ngrok")) is False
        assert "EPHEMERAL_INGRESS" in caplog.text

    def test_webhook_checks_exposure_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[Settings] = []
        monkeypatch.setattr(webhook, "_exposure_checked", False)
        monkeypatch.setattr(
            webhook, "warn_insecure_exposure", lambda s: calls.append(s) or True
        )
        webhook.check_exposure_once()
        webhook.check_exposure_once()
        assert len(calls) == 1

    def test_first_request_triggers_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        calls: list[Settings] = []
        monkeypatch.setattr(webhook, "_exposure_checked", False)
        monkeypatch.setattr(
            webhook, "warn_insecure_exposure", lambda s: calls.append(s) or True
        )
        app = FastAPI()
        app.include_router(webhook.router)
        TestClient(app).post("/webhook", content=b"{}")
        assert len(calls) == 1

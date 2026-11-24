"""Tests for StickyNotifier (B4)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from app.services import notify as n
from app.services.github import GitHubAPIError
from app.services.notify import MARKER, NotifyContext, StickyNotifier

REAL = httpx.AsyncClient
SHA = "a" * 40


class FakeGH:
    def __init__(self) -> None:
        self._settings = SimpleNamespace(github_api_base_url="https://gh.test")

    async def _call_with_fresh_token_on_401(self, owner, repo, op):
        return await op("tok")


class Server:
    """Tiny in-memory GitHub."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.comments: list[dict] = []
        self.next_id = 100
        self.fail_contains: dict[str, int] = {}
        self.raise_net = False
        self.pages: list[list[dict]] | None = None

    def handler(self, req: httpx.Request) -> httpx.Response:
        if self.raise_net:
            raise httpx.ConnectError("boom")
        path = req.url.path
        body = json.loads(req.content) if req.content else None
        self.calls.append((req.method, path, body))
        for frag, code in self.fail_contains.items():
            if frag in path:
                return httpx.Response(code, json={"message": "x"})
        if req.method == "GET" and path.endswith("/comments"):
            if self.pages is not None:
                page = int(req.url.params.get("page", "1"))
                data = self.pages[page - 1] if page <= len(self.pages) else []
                return httpx.Response(200, json=data)
            return httpx.Response(200, json=self.comments)
        if req.method == "POST" and path.endswith("/comments"):
            self.next_id += 1
            c = {"id": self.next_id, "body": body["body"]}
            self.comments.append(c)
            return httpx.Response(201, json=c)
        if req.method == "PATCH":
            cid = int(path.rsplit("/", 1)[1])
            for c in self.comments:
                if c["id"] == cid:
                    c["body"] = body["body"]
                    return httpx.Response(200, json=c)
            return httpx.Response(404, json={})
        if path.endswith("/deployments"):
            self.next_id += 1
            return httpx.Response(201, json={"id": self.next_id})
        return httpx.Response(201, json={"ok": True})

    def paths(self, method: str | None = None) -> list[str]:
        return [p for m, p, _ in self.calls if method is None or m == method]

    def statuses(self) -> list[dict]:
        return [b for m, p, b in self.calls if p == f"/repos/o/r/statuses/{SHA}"]


@pytest.fixture
def srv():
    s = Server()
    transport = httpx.MockTransport(s.handler)
    with patch("httpx.AsyncClient", lambda *a, **k: REAL(transport=transport)):
        yield s


def rec(**kw):
    d = dict(comment_id=None, deployment_id=None, url=None, served_sha=None)
    d.update(kw)
    return SimpleNamespace(**d)


def ctx(record="default"):
    return NotifyContext("o", "r", 7, SHA, rec() if record == "default" else record)


@pytest.fixture
def nt():
    return StickyNotifier(FakeGH())


async def test_single_comment_across_lifecycle(srv, nt):
    c = ctx()
    await nt.building(c)
    await nt.ready(c, "https://u", 75)
    await nt.failed(c, "boom")
    await nt.ready(c, "https://u")
    assert len(srv.comments) == 1
    assert srv.comments[0]["body"].startswith(MARKER)
    assert c.record.comment_id == srv.comments[0]["id"]
    assert srv.paths("POST").count("/repos/o/r/issues/7/comments") == 1
    assert c.record.deployment_id is not None


async def test_endpoints_per_state(srv, nt):
    c = ctx()
    await nt.building(c)
    st = srv.statuses()
    assert st[-1]["state"] == "pending" and st[-1]["context"] == "ephemeral/preview"
    dep = next(b for m, p, b in srv.calls if p == "/repos/o/r/deployments")
    assert dep["environment"] == "preview/pr-7" and dep["required_contexts"] == []
    did = c.record.deployment_id
    last = srv.calls[-1]
    assert last[1] == f"/repos/o/r/deployments/{did}/statuses"
    assert last[2]["state"] == "in_progress"

    await nt.ready(c, "https://u", 61)
    st = srv.statuses()
    assert st[-1]["state"] == "success" and st[-1]["target_url"] == "https://u"
    assert srv.calls[-1][2] == {
        "state": "success",
        "environment_url": "https://u",
        "auto_inactive": True,
    }
    assert "built in 1m01s" in srv.comments[0]["body"]

    await nt.failed(c, "r" * 300)
    st = srv.statuses()
    assert st[-1]["state"] == "failure" and len(st[-1]["description"]) <= 140
    assert srv.calls[-1][2]["state"] == "failure"

    n_status = len(st)
    await nt.removed(c)
    assert srv.calls[-1][2] == {"state": "inactive"}
    assert "Preview removed" in srv.comments[0]["body"]
    assert len(srv.statuses()) == n_status


async def test_out_of_order_creates_deployment(srv, nt):
    c = ctx()
    await nt.removed(c)
    assert "/repos/o/r/deployments" in srv.paths("POST")
    assert srv.calls[-1][2] == {"state": "inactive"}


async def test_marker_fallback_search_and_pagination(srv, nt):
    other = [{"id": i, "body": "hi"} for i in range(100)]
    srv.pages = [other, [{"id": 555, "body": MARKER + "\nold"}]]
    srv.comments = [{"id": 555, "body": MARKER}]
    c = ctx()
    await nt.ready(c, "https://u")
    assert c.record.comment_id == 555
    assert "/repos/o/r/issues/comments/555" in srv.paths("PATCH")
    assert "/repos/o/r/issues/7/comments" not in srv.paths("POST")


async def test_marker_not_found_creates(srv, nt):
    srv.pages = [[{"id": 1, "body": "x"}]]
    c = ctx()
    await nt.building(c)
    assert c.record.comment_id is not None
    assert len(srv.paths("GET")) == 1


async def test_building_shows_current_preview(srv, nt):
    c = ctx(rec(url="https://u", served_sha="b" * 40))
    await nt.building(c)
    assert "Current preview (`bbbbbbb`): https://u" in srv.comments[0]["body"]


async def test_404_recreates(srv, nt):
    c = ctx(rec(comment_id=999, deployment_id=5))
    await nt.ready(c, "https://u")
    assert len(srv.comments) == 1
    assert c.record.comment_id == srv.comments[0]["id"] != 999


async def test_record_none(srv, nt):
    c = ctx(None)
    await nt.building(c)
    await nt.ready(c, "https://u")
    assert len(srv.comments) == 1
    await nt.failed(c, "x")
    await nt.removed(c)


async def test_errors_swallowed_http(srv, nt):
    srv.fail_contains = {"/deployments": 403, "/statuses/": 500, "/issues/": 500}
    c = ctx()
    await nt.building(c)
    await nt.ready(c, "u")
    await nt.failed(c, "r")
    await nt.removed(c)


async def test_deployment_failure_does_not_skip_comment_and_warns_once(
    srv, nt, caplog
):
    srv.fail_contains = {"/deployments": 403}
    c = ctx()
    with caplog.at_level("WARNING"):
        await nt.building(c)
        await nt.ready(c, "u")
    assert len(srv.comments) == 1
    assert any(p.startswith("/repos/o/r/statuses") for p in srv.paths("POST"))
    warns = [r for r in caplog.records if "deployment" in r.getMessage()]
    assert len(warns) == 1


async def test_errors_swallowed_network(srv, nt):
    srv.raise_net = True
    c = ctx()
    await nt.building(c)
    await nt.ready(c, "u")
    await nt.failed(c, "r")
    await nt.removed(c)


async def test_non_404_patch_error_swallowed(srv, nt):
    srv.fail_contains = {"/issues/comments/": 500}
    c = ctx(rec(comment_id=3, deployment_id=1))
    await nt.ready(c, "u")
    assert srv.comments == []


async def test_api_error_carries_status(srv, nt):
    srv.fail_contains = {"/x": 418}
    with pytest.raises(GitHubAPIError) as ei:
        await nt._api(ctx(), "GET", "/x")
    assert ei.value.status_code == 418


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            n.build_building_body("abcdef1234", None, None),
            ["🟡 Preview building · `abcdef1`", "updates automatically"],
        ),
        (
            n.build_ready_body("abcdef1234", "https://u", None),
            ["✅ Preview ready · `abcdef1`", "🔗 https://u", "removed when the PR closes"],
        ),
        (n.build_ready_body("abcdef1234", "https://u", 125), ["built in 2m05s"]),
        (
            n.build_failed_body("abcdef1234", "bad"),
            ["❌ Preview failed", "**Reason:** bad"],
        ),
        (
            n.build_failed_body("abcdef1234", "bad", "line1", "https://old", "9999999999"),
            [
                "<details>",
                "```text\nline1\n```",
                "Last good preview still live: https://old (`9999999`)",
            ],
        ),
        (
            n.build_removed_body(),
            ["🗑️ Preview removed", "containers, volumes and images"],
        ),
    ],
)
def test_bodies(body, expected):
    assert body.startswith(MARKER)
    for e in expected:
        assert e in body


def test_failed_no_details_without_tail():
    assert "<details>" not in n.build_failed_body("a", "r")


def test_backticks_neutralized():
    b = n.build_failed_body("abc", "r", "x ``` y")
    assert b.count("```") == 2


def test_long_tail_truncated():
    b = n.build_failed_body("abc", "r", "x" * 200_000, "https://old", "b" * 40)
    assert len(b) < 60_000
    assert "truncated" in b
    assert b.rstrip().endswith("(`bbbbbbb`)")


def test_huge_reason_still_bounded():
    b = n.build_failed_body("abc", "r" * 70_000, "tiny")
    assert len(b) < 60_000

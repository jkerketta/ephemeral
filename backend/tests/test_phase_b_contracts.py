"""Contracts shared by Phase B tasks: ingress labels/URLs, notifier, config."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import Settings
from app.services import ingress
from app.services.notify import LegacyNotifier, NotifyContext


def _s(**kw) -> Settings:
    return Settings(github_webhook_secret="s", **kw)


@pytest.mark.parametrize(
    ("mode", "scheme", "entry"),
    [("local", "http", "web"), ("cloudflare-tunnel", "https", "web"), ("acme", "https", "websecure")],
)
def test_ingress_modes(mode: str, scheme: str, entry: str) -> None:
    s = _s(ingress=mode)
    assert ingress.preview_url("h.example", s) == f"{scheme}://h.example"
    labels = ingress.router_labels("r", "h.example", 3000, s, network="proj_default")
    assert labels["traefik.docker.network"] == "proj_default"
    assert labels["traefik.http.routers.r.entrypoints"] == entry
    assert labels["traefik.http.routers.r.rule"] == "Host(`h.example`)"
    assert labels["traefik.http.services.r.loadbalancer.server.port"] == "3000"
    assert ("traefik.http.routers.r.tls.certresolver" in labels) is (mode == "acme")


def test_ingress_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError):
        ingress.ingress_mode(_s(ingress="cloudflare"))


def test_basic_auth_middleware_escapes_dollars() -> None:
    labels = ingress.router_labels(
        "r", "h", 80, _s(preview_basic_auth="u:$apr1$x$y"), network="n"
    )
    assert labels["traefik.http.routers.r.middlewares"] == ingress.PREVIEW_AUTH_MIDDLEWARE
    assert labels[
        f"traefik.http.middlewares.{ingress.PREVIEW_AUTH_MIDDLEWARE}.basicauth.users"
    ] == "u:$$apr1$$x$$y"


def test_trust_policy_defaults() -> None:
    s = _s()
    assert s.fork_prs == "label" and s.skip_drafts is True
    assert s.allowed_owners_set == frozenset() and s.preview_domain == s.traefik_domain


async def test_legacy_notifier_is_best_effort() -> None:
    gh = MagicMock()
    gh.create_commit_status = AsyncMock(side_effect=RuntimeError("boom"))
    gh.post_pr_comment = AsyncMock(side_effect=RuntimeError("boom"))
    n = LegacyNotifier(gh)
    ctx = NotifyContext("o", "r", 1, "a" * 40)
    await n.building(ctx)
    await n.ready(ctx, "http://x")
    await n.failed(ctx, "why", "tail")
    await n.removed(ctx)
    assert gh.post_pr_comment.await_count == 2


def test_production_default_notifier_is_sticky() -> None:
    import importlib

    import app.services.github as gh

    src = importlib.util.find_spec("app.services.github").origin
    assert "self.notifier: PreviewNotifier = StickyNotifier(self)" in open(src).read()
    assert gh.StickyNotifier is not None

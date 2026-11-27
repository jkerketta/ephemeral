"""Naming contract (plan §1.1; fixes S4, R13): injective, lowercase,
DNS-safe scope shared by Compose projects, containers, routers and
hostnames."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from pipeline_helpers import web_model, wire_pipeline

from app.config import Settings
from app.services.docker import (
    DNS_LABEL_MAX,
    preview_host_label,
    preview_hostname,
    render_override,
)
from app.services.github import (
    GitHubService,
    _legacy_stack_project,
    _stack_project,
    preview_scope,
)

# docker compose: lowercase alnum, '-' and '_', must start alnum.
COMPOSE_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
DNS_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        github_app_id="12345",
        github_webhook_secret="test-secret-for-hmac",
        traefik_domain="ephemeral.local",
    )


class TestPreviewScope:
    def test_separator_makes_concatenation_collisions_distinct(self) -> None:
        # Old scheme: both became "abc".
        assert preview_scope("ab/c") != preview_scope("a/bc")
        assert _stack_project("ab/c", 1) != _stack_project("a/bc", 1)
        assert preview_hostname(1, "d", preview_scope("ab/c")) != (
            preview_hostname(1, "d", preview_scope("a/bc"))
        )

    def test_slug_collisions_are_disambiguated_by_hash(self) -> None:
        # Punctuation folds to '-', so the slugs match; the hash differs.
        assert preview_scope("o/my.repo") != preview_scope("o/my-repo")
        assert preview_scope("o/my.repo").startswith("o-my-repo-")

    def test_uppercase_is_lowercased_and_case_insensitive(self) -> None:
        scope = preview_scope("MyOrg/WebApp")
        assert scope == scope.lower()
        # GitHub names are case-insensitive: same repo, same scope.
        assert scope == preview_scope("myorg/webapp")
        project = _stack_project("MyOrg/WebApp", 3)
        assert COMPOSE_PROJECT_RE.fullmatch(project)
        host = preview_hostname(3, "ephemeral.local", scope)
        assert host == host.lower()

    def test_shape_and_prefix(self) -> None:
        scope = preview_scope("owner/repo")
        assert re.fullmatch(r"owner-repo-[0-9a-f]{6}", scope)
        assert _stack_project("owner/repo", 42) == f"ephemeral-pr-42-{scope}"
        assert preview_host_label(42, scope) == f"pr-42-{scope}"

    def test_long_names_stay_within_dns_label_limit(self) -> None:
        full = f"{'o' * 39}/{'r' * 100}"
        scope = preview_scope(full)
        assert len(scope) <= 48
        label = preview_host_label(999_999, scope)
        assert len(label) <= DNS_LABEL_MAX
        assert DNS_LABEL_RE.fullmatch(label)
        assert COMPOSE_PROJECT_RE.fullmatch(_stack_project(full, 999_999))

    def test_truncation_never_leaves_edge_dashes(self) -> None:
        # Char 20 of the repo slug is a dash.
        scope = preview_scope(f"owner/{'a' * 19}-bbbbbbbb")
        assert "--" not in scope
        assert DNS_LABEL_RE.fullmatch(scope)

    def test_parts_never_empty(self) -> None:
        scope = preview_scope("___/...")
        assert re.fullmatch(r"o-r-[0-9a-f]{6}", scope)

    def test_stable_across_calls(self) -> None:
        assert preview_scope("Acme/Thing") == preview_scope("Acme/Thing")
        assert _stack_project("Acme/Thing", 5) == _stack_project("Acme/Thing", 5)

    def test_project_name_includes_owner(self) -> None:
        # R13: the old pre-V2 container name used only the repo.
        assert _stack_project("alice/app", 1) != _stack_project("bob/app", 1)

    def test_legacy_project_name_is_the_pre_change_scheme(self) -> None:
        assert _legacy_stack_project("owner/repo", 42) == (
            "ephemeral-pr-42-ownerrepo"
        )


class TestHostLabel:
    def test_without_scope(self) -> None:
        assert preview_host_label(7) == "pr-7"
        assert preview_hostname(7, "ephemeral.local") == "pr-7.ephemeral.local"

    def test_oversized_scope_is_shortened_deterministically(self) -> None:
        a = preview_host_label(1, "x" * 80)
        b = preview_host_label(1, "x" * 81)
        assert len(a) <= DNS_LABEL_MAX and len(b) <= DNS_LABEL_MAX
        assert a != b
        assert a == preview_host_label(1, "x" * 80)
        assert DNS_LABEL_RE.fullmatch(a)


class TestOwnershipLabels:
    def test_managed_and_repo_labels(self, settings: Settings) -> None:
        scope = preview_scope("Owner/Repo")
        text = render_override(
            web_model(),
            settings=settings,
            repo_full_name="Owner/Repo",
            pr_number=7,
            sha="a" * 40,
            preview_id="id-1",
            router=f"preview-{scope}-7",
            hostname=preview_hostname(7, "ephemeral.local", scope),
        )
        labels = yaml.safe_load(text.replace("!reset ", ""))["services"]["web"]["labels"]
        assert labels["ephemeral.managed"] == "true"
        assert labels["ephemeral.repo"] == "owner/repo"
        assert labels["ephemeral.pr"] == "7"
        assert labels["ephemeral.preview"] == "true"
        assert labels[f"traefik.http.routers.preview-{scope}-7.rule"] == (
            f"Host(`pr-7-{scope}.ephemeral.local`)"
        )


class TestCreatePreviewUsesNewNames:
    @pytest.mark.asyncio
    async def test_project_router_and_url(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = GitHubService(settings)
        docker = MagicMock()
        docker._db = None
        wire_pipeline(service, docker, tmp_path)

        result = await service.create_preview(
            "MyOrg", "WebApp", 9, "main", "a" * 40, docker_service=docker
        )

        scope = preview_scope("MyOrg/WebApp")
        project = docker.compose_build.call_args.args[0]
        assert project == f"ephemeral-pr-9-{scope}"
        assert COMPOSE_PROJECT_RE.fullmatch(project)
        docker.wait_ready.assert_awaited_once_with(f"pr-9-{scope}.ephemeral.local")
        assert result["preview_url"] == f"http://pr-9-{scope}.ephemeral.local"

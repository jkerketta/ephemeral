"""Ingress modes in the root compose file (R1, plan §1.9).

Traefik serves ``web`` (:80) and ``websecure`` (:443) with an ACME
resolver named after ``ingress.CERT_RESOLVER``; cloudflared is an opt-in
profile; the backend gets every Phase B setting with config.py defaults.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.config import Settings
from app.services.ingress import CERT_RESOLVER

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())


def _args(compose: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for arg in compose["services"]["traefik"]["command"]:
        key, _, value = arg.partition("=")
        out[key.lower()] = value
    return out


def _env(compose: dict) -> dict[str, str]:
    env = compose["services"]["ephemeral"]["environment"]
    return dict(item.split("=", 1) for item in env if "=" in item)


def _labels(compose: dict) -> dict[str, str]:
    labels = compose["services"]["ephemeral"]["labels"]
    return dict(item.split("=", 1) for item in labels)


class TestTraefikStatic:
    def test_entrypoints(self, compose: dict) -> None:
        args = _args(compose)
        assert args["--entrypoints.web.address"] == ":80"
        assert args["--entrypoints.websecure.address"] == ":443"

    def test_kept_defaults(self, compose: dict) -> None:
        args = _args(compose)
        # H1: no Traefik API/dashboard at all (nothing to expose by mistake).
        assert not any(key.startswith("--api") for key in args)
        assert args["--log.level"] == "INFO"
        assert args["--accesslog"] == "true"
        assert args["--providers.docker.endpoint"] == "unix:///var/run/docker.sock"

    def test_acme_resolver_matches_ingress_contract(self, compose: dict) -> None:
        args = _args(compose)
        prefix = f"--certificatesresolvers.{CERT_RESOLVER}.acme"
        assert args[f"{prefix}.email"] == "${ACME_EMAIL:-}"
        assert args[f"{prefix}.storage"] == "/letsencrypt/acme.json"
        assert args[f"{prefix}.httpchallenge.entrypoint"] == "web"

    def test_ports_and_acme_volume(self, compose: dict) -> None:
        traefik = compose["services"]["traefik"]
        assert {"80:80", "443:443"} <= set(traefik["ports"])
        assert "letsencrypt:/letsencrypt" in traefik["volumes"]
        assert "letsencrypt" in compose["volumes"]


class TestBackendRouters:
    def test_web_router_unchanged(self, compose: dict) -> None:
        labels = _labels(compose)
        rule = labels["traefik.http.routers.ephemeral.rule"]
        assert "${TRAEFIK_DOMAIN" in rule and "${EPHEMERAL_TUNNEL_HOST" in rule
        assert labels["traefik.http.routers.ephemeral.entrypoints"] == "web"

    def test_secure_router(self, compose: dict) -> None:
        labels = _labels(compose)
        prefix = "traefik.http.routers.ephemeral-secure"
        assert labels[f"{prefix}.rule"] == labels["traefik.http.routers.ephemeral.rule"]
        assert labels[f"{prefix}.entrypoints"] == "websecure"
        assert labels[f"{prefix}.tls"] == "true"
        assert labels[f"{prefix}.tls.certresolver"] == "${TRAEFIK_CERTRESOLVER:-}"
        assert labels[f"{prefix}.service"] == "ephemeral"


class TestCloudflared:
    def test_profile_and_hardening(self, compose: dict) -> None:
        svc = compose["services"]["cloudflared"]
        assert svc["profiles"] == ["cloudflare"]
        image, _, tag = svc["image"].partition(":")
        assert image == "cloudflare/cloudflared"
        assert tag and tag != "latest", "pin a version tag"
        assert svc["command"] == "tunnel --no-autoupdate run"
        assert "TUNNEL_TOKEN=${CLOUDFLARE_TUNNEL_TOKEN:-}" in svc["environment"]
        assert svc["restart"] == "unless-stopped"
        assert svc["networks"] == ["ephemeral-proxy"]
        assert "no-new-privileges:true" in svc["security_opt"]
        assert "volumes" not in svc


class TestBackendEnvironment:
    @pytest.mark.parametrize(
        ("var", "field"),
        [
            ("EPHEMERAL_INGRESS", "ingress"),
            ("ACME_EMAIL", "acme_email"),
            ("EPHEMERAL_PREVIEW_BASIC_AUTH", "preview_basic_auth"),
            ("EPHEMERAL_ALLOWED_OWNERS", "allowed_owners"),
            ("EPHEMERAL_ALLOWED_REPOS", "allowed_repos"),
            ("EPHEMERAL_FORK_PRS", "fork_prs"),
            ("EPHEMERAL_FORK_LABEL", "fork_label"),
            ("EPHEMERAL_SKIP_DRAFTS", "skip_drafts"),
            ("EPHEMERAL_HARDEN_OPTOUT_REPOS", "harden_optout_repos"),
            ("EPHEMERAL_COMPOSE_TRUSTED_REPOS", "compose_trusted_repos"),
            ("EPHEMERAL_PREVIEW_MEMORY", "preview_memory"),
            ("EPHEMERAL_PREVIEW_CPUS", "preview_cpus"),
            ("EPHEMERAL_PREVIEW_PIDS", "preview_pids"),
            ("EPHEMERAL_PREVIEW_READY_TIMEOUT", "preview_ready_timeout"),
            ("EPHEMERAL_GUARD_CONTAINER", "guard_container"),
            ("EPHEMERAL_ALLOW_UNGUARDED", "allow_unguarded"),
            ("EPHEMERAL_TRAEFIK_CONTAINER", "traefik_container"),
        ],
    )
    def test_forwarded_with_config_defaults(
        self, compose: dict, var: str, field: str
    ) -> None:
        value = _env(compose)[var]
        prefix = f"${{{var}:-"
        assert value.startswith(prefix) and value.endswith("}")
        default = value[len(prefix) : -1]
        expected = Settings.model_fields[field].default
        if isinstance(expected, bool):
            expected = str(expected).lower()
        assert default == str(expected)

"""Plan §1.8: the generated override file (replaces the attach_traefik
recreate; fixes S5, R12). Hardening/label/allowlist assertions that used
to target the recreated web container now target the override."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pipeline_helpers import web_model

from app.config import Settings
from app.services.docker import DockerServiceError, render_override

REPO = "Owner/Repo"
SHA = "c0ffee" + "0" * 34
ROUTER = "preview-owner-repo-b0a937-7"
HOST = "pr-7-owner-repo-b0a937.ephemeral.local"


class _ResetLoader(yaml.SafeLoader):
    pass


_ResetLoader.add_constructor("!reset", lambda loader, node: "!reset")


def _parse(text: str) -> dict[str, Any]:
    return yaml.load(text, Loader=_ResetLoader)  # noqa: S506 - SafeLoader subclass


def _settings(**kw: Any) -> Settings:
    return Settings(github_app_id="1", github_webhook_secret="s", **kw)


def _render(model: dict[str, Any] | None = None, settings: Settings | None = None, repo: str = REPO) -> dict[str, Any]:
    text = render_override(
        model or _stack(),
        settings=settings or _settings(),
        repo_full_name=repo,
        pr_number=7,
        sha=SHA,
        preview_id="row-uuid",
        router=ROUTER,
        hostname=HOST,
    )
    assert "ports: !reset []" in text
    return _parse(text)


def _stack(**web: Any) -> dict[str, Any]:
    model = web_model(**web)
    model["services"]["db"] = {"image": "postgres", "networks": {"back": None}}
    model["networks"]["back"] = {"name": "proj_back"}
    return model


def test_every_service_gets_ownership_limits_and_hardening() -> None:
    doc = _render()
    for name in ("web", "db"):
        svc = doc["services"][name]
        assert {k: svc["labels"][k] for k in (
            "ephemeral.managed", "ephemeral.repo", "ephemeral.pr",
            "ephemeral.sha", "ephemeral.preview_id",
        )} == {
            "ephemeral.managed": "true",
            "ephemeral.repo": "owner/repo",
            "ephemeral.pr": "7",
            "ephemeral.sha": SHA,
            "ephemeral.preview_id": "row-uuid",
        }
        assert svc["deploy"]["resources"]["limits"] == {
            "memory": "512m", "cpus": "0.5", "pids": 256,
        }
        assert svc["cap_drop"] == ["ALL"]
        assert svc["security_opt"] == ["no-new-privileges:true"]
        assert svc["ports"] == "!reset"
        assert svc["restart"] == "unless-stopped"
    db = doc["services"]["db"]
    assert "ephemeral.preview" not in db["labels"]
    assert "networks" not in db and "read_only" not in db
    assert not any(k.startswith("traefik.") for k in db["labels"])


def test_web_service_routing_networks_and_hardening() -> None:
    doc = _render()
    web = doc["services"]["web"]
    assert web["labels"]["ephemeral.preview"] == "true"
    assert web["labels"]["ephemeral.web"] == "true"
    assert web["labels"]["traefik.enable"] == "true"
    assert web["labels"]["traefik.docker.network"] == "ephemeral-proxy"
    assert web["labels"][f"traefik.http.routers.{ROUTER}.rule"] == f"Host(`{HOST}`)"
    assert web["labels"][f"traefik.http.routers.{ROUTER}.entrypoints"] == "web"
    assert web["labels"][f"traefik.http.services.{ROUTER}.loadbalancer.server.port"] == "3000"
    assert web["networks"] == ["default", "ephemeral-proxy"]
    assert web["read_only"] is True
    assert web["tmpfs"] == ["/tmp:size=64m"]
    assert doc["networks"] == {
        "ephemeral-proxy": {"external": True, "name": "ephemeral-proxy"},
        "default": {},
    }
    # The control network is never referenced.
    assert "ephemeral-control" not in json.dumps(doc)


def test_web_on_named_networks_only_keeps_them_without_default() -> None:
    model = _stack(networks={"back": None})
    doc = _render(model)
    assert doc["services"]["web"]["networks"] == ["back", "ephemeral-proxy"]
    assert "default" not in doc["networks"]


def test_web_without_networks_key_joins_default() -> None:
    model = _stack()
    del model["services"]["web"]["networks"]
    assert _render(model)["services"]["web"]["networks"] == ["default", "ephemeral-proxy"]


def test_acme_ingress_and_port_label() -> None:
    model = _stack(labels={"ephemeral.web": "true", "ephemeral.port": "8080"})
    labels = _render(model, _settings(ingress="acme"))["services"]["web"]["labels"]
    assert labels[f"traefik.http.routers.{ROUTER}.entrypoints"] == "websecure"
    assert labels[f"traefik.http.routers.{ROUTER}.tls"] == "true"
    assert labels[f"traefik.http.services.{ROUTER}.loadbalancer.server.port"] == "8080"


def test_lowest_expose_is_the_port() -> None:
    labels = _render(_stack(expose=["9000", "4000"]))["services"]["web"]["labels"]
    assert labels[f"traefik.http.services.{ROUTER}.loadbalancer.server.port"] == "4000"


def test_dollar_escaping_without_double_escaping_basic_auth() -> None:
    settings = _settings(preview_basic_auth="u:$apr1$x$y", preview_memory="5$12m")
    doc = _render(_stack(), settings, repo="Owner/Re$po")
    web = doc["services"]["web"]
    assert web["labels"]["ephemeral.repo"] == "owner/re$$po"
    users = next(v for k, v in web["labels"].items() if k.endswith("basicauth.users"))
    assert users == "u:$$apr1$$x$$y"  # escaped once (by router_labels)
    assert web["deploy"]["resources"]["limits"]["memory"] == "5$$12m"


def test_lower_user_limits_are_kept_higher_are_capped() -> None:
    model = _stack(deploy={"resources": {"limits": {"memory": "268435456", "cpus": 0.25, "pids": 50}}})
    model["services"]["db"]["deploy"] = {"resources": {"limits": {"memory": "1g", "cpus": 2, "pids": 0}}}
    doc = _render(model)
    assert doc["services"]["web"]["deploy"]["resources"]["limits"] == {
        "memory": "268435456", "cpus": "0.25", "pids": 50,
    }
    assert doc["services"]["db"]["deploy"]["resources"]["limits"] == {
        "memory": "512m", "cpus": "0.5", "pids": 256,
    }


class TestServerSideHardenAllowlist:
    """``ephemeral.harden=false`` only relaxes read_only/tmpfs for repos on
    EPHEMERAL_HARDEN_OPTOUT_REPOS; cap_drop/no-new-privileges always stay."""

    @staticmethod
    def _optout_model() -> dict[str, Any]:
        return _stack(labels={"ephemeral.web": "true", "ephemeral.harden": "false"})

    def test_label_ignored_for_non_allowlisted_repo(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            web = _render(self._optout_model())["services"]["web"]
        assert web["read_only"] is True and web["tmpfs"] == ["/tmp:size=64m"]
        assert "EPHEMERAL_HARDEN_OPTOUT_REPOS" in caplog.text

    def test_label_honored_for_allowlisted_repo(self) -> None:
        settings = _settings(harden_optout_repos="owner/repo")
        web = _render(self._optout_model(), settings)["services"]["web"]
        assert "read_only" not in web and "tmpfs" not in web
        assert web["cap_drop"] == ["ALL"]
        assert web["security_opt"] == ["no-new-privileges:true"]

    def test_allowlist_without_label_keeps_hardening(self) -> None:
        settings = _settings(harden_optout_repos="owner/repo")
        assert _render(_stack(), settings)["services"]["web"]["read_only"] is True


def test_web_with_network_mode_is_rejected() -> None:
    with pytest.raises(DockerServiceError, match="network_mode"):
        _render(_stack(network_mode="service:db"))


def test_no_web_service_is_rejected() -> None:
    model = _stack(labels={})
    with pytest.raises(DockerServiceError, match="exactly one service"):
        _render(model)


def _compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, check=False
    )
    return probe.returncode == 0


@pytest.mark.skipif(not _compose_available(), reason="docker compose CLI not installed")
def test_real_compose_merges_the_override(tmp_path: Path) -> None:
    """``docker compose config`` (no daemon, no build) accepts the
    generated file: ``!reset`` drops ports, deploy limits merge without
    the mem_limit/cpus conflict, the proxy network is external."""
    user = tmp_path / "compose.yaml"
    user.write_text(
        "services:\n"
        "  web:\n"
        "    build: .\n"
        '    labels: {"ephemeral.web": "true"}\n'
        '    ports: ["8080:3000"]\n'
        "    deploy: {resources: {limits: {cpus: '0.25'}}}\n"
        "  db:\n"
        "    image: postgres\n"
    )
    model = _stack()
    model["services"]["db"] = {"image": "postgres", "networks": {"default": None}}
    override = tmp_path.parent / f"{tmp_path.name}-override.yml"
    override.write_text(
        render_override(
            model, settings=_settings(), repo_full_name=REPO, pr_number=7,
            sha=SHA, preview_id="row", router=ROUTER, hostname=HOST,
        )
    )
    result = subprocess.run(
        ["docker", "compose", "-p", "ephemeral-pr-7-t", "-f", str(user),
         "-f", str(override), "config", "--format", "json"],
        cwd=tmp_path, capture_output=True, check=False,
        # Real HOME: the compose plugin may live in ~/.docker/cli-plugins.
        env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")},
    )
    assert result.returncode == 0, result.stderr.decode()
    merged = json.loads(result.stdout)
    web = merged["services"]["web"]
    assert not web.get("ports")
    assert web["read_only"] is True
    assert set(web["networks"]) == {"default", "ephemeral-proxy"}
    assert web["deploy"]["resources"]["limits"]["pids"] == 256
    assert merged["networks"]["ephemeral-proxy"]["external"] is True
    assert merged["services"]["db"]["labels"]["ephemeral.managed"] == "true"

"""Plan §1.7: allowlist over the normalized ``docker compose config``
model (second policy pass, fixes S2/S3). Models mirror real Compose
``config --format json`` output: absolute paths, dict networks/labels,
long-form volumes, ``deploy.placement: {}``."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.services.docker import (
    DockerServiceError,
    normalized_policy_violations,
    parse_size,
    resolve_web_port,
    web_service_name,
)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "web").mkdir(parents=True)
    return root


@pytest.fixture
def settings() -> Settings:
    return Settings(github_app_id="1", github_webhook_secret="s")


def _model(checkout: Path, **web: Any) -> dict[str, Any]:
    """A realistic, fully allowed project (web + db + named volume)."""
    model: dict[str, Any] = {
        "name": "proj",
        "networks": {
            "default": {"name": "proj_default", "ipam": {}},
            "back": {"name": "proj_back", "ipam": {}},
        },
        "volumes": {"data": {"name": "proj_data"}},
        "services": {
            "web": {
                "build": {"context": str(checkout), "dockerfile": "Dockerfile"},
                "command": None,
                "entrypoint": None,
                "environment": {"PORT": "3000"},
                "expose": ["3000"],
                "labels": {"ephemeral.web": "true", "com.example.team": "x"},
                "networks": {"default": None, "back": {"aliases": ["api"]}},
                "depends_on": {"db": {"condition": "service_started", "required": True}},
                "deploy": {
                    "resources": {"limits": {"cpus": 0.25, "memory": "268435456"}},
                    "placement": {},
                },
                "shm_size": "67108864",
                "extra_hosts": ["a=1.2.3.4"],
                "volumes": [
                    {"type": "volume", "source": "data", "target": "/data", "volume": {}},
                    {"type": "tmpfs", "target": "/cache"},
                ],
                "healthcheck": {"test": ["CMD", "true"]},
                "restart": "always",
                "x-note": "ignored",
            },
            "db": {
                "command": None,
                "entrypoint": None,
                "image": "postgres:16",
                "networks": {"back": None},
                "env_file": [{"path": str(checkout / ".env"), "required": True}],
            },
        },
        "x-meta": {"k": 1},
    }
    model["services"]["web"].update(web)
    return model


def test_realistic_project_is_allowed(checkout: Path, settings: Settings) -> None:
    assert normalized_policy_violations(_model(checkout), checkout, settings) == []


def _violations(checkout: Path, mutate) -> str:
    model = _model(checkout)
    mutate(model)
    found = normalized_policy_violations(model, checkout)
    assert found, "expected a violation"
    return "; ".join(found)


def _web(model: dict[str, Any]) -> dict[str, Any]:
    return model["services"]["web"]


def _escape_root(checkout: Path) -> str:
    return str(checkout.parent)


REJECTIONS = [
    ("top-level secrets", lambda m, c: m.update(secrets={"s": {"file": "/etc/shadow"}}), "top-level secrets"),
    ("top-level configs", lambda m, c: m.update(configs={"c": {"file": "/x"}}), "top-level configs"),
    ("external network", lambda m, c: m["networks"]["back"].update(external=True, name="ephemeral-control"), "external"),
    ("external network dict", lambda m, c: m["networks"]["back"].update(external={"name": "x"}), "external"),
    ("foreign network name", lambda m, c: m["networks"]["back"].update(name="ephemeral_ephemeral-control"), "escapes project scoping"),
    ("network driver", lambda m, c: m["networks"]["back"].update(driver="macvlan"), "driver"),
    ("network driver_opts", lambda m, c: m["networks"]["back"].update(driver_opts={"x": "y"}), "driver_opts is not allowed"),
    ("network ipam subnet", lambda m, c: m["networks"]["back"].update(ipam={"config": [{"subnet": "10.0.0.0/8"}]}), "custom ipam"),
    ("external volume", lambda m, c: m["volumes"]["data"].update(external=True), "external volumes"),
    ("volume driver", lambda m, c: m["volumes"]["data"].update(driver="nfs"), "driver"),
    ("volume driver_opts bind", lambda m, c: m["volumes"]["data"].update(driver_opts={"type": "none", "device": "/"}), "driver_opts is not allowed"),
    ("bind mount (relative resolved)", lambda m, c: _web(m)["volumes"].append({"type": "bind", "source": str(c / "x"), "target": "/x"}), "bind mount"),
    ("docker socket", lambda m, c: _web(m)["volumes"].append({"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}), "bind mount"),
    ("npipe", lambda m, c: _web(m)["volumes"].append({"type": "npipe", "source": "x", "target": "/x"}), "npipe mount"),
    ("foreign named volume", lambda m, c: _web(m)["volumes"].append({"type": "volume", "source": "other_vol", "target": "/x"}), "not project-local"),
    ("short-form leftover", lambda m, c: _web(m)["volumes"].append("/:/host"), "not normalized"),
    ("privileged", lambda m, c: _web(m).update(privileged=True), "privileged is not allowed"),
    ("pid host", lambda m, c: _web(m).update(pid="host"), "pid is not allowed"),
    ("ipc host", lambda m, c: _web(m).update(ipc="host"), "ipc is not allowed"),
    ("uts", lambda m, c: _web(m).update(uts="host"), "uts is not allowed"),
    ("userns", lambda m, c: _web(m).update(userns_mode="host"), "userns_mode"),
    ("cgroup", lambda m, c: _web(m).update(cgroup="host"), "cgroup is not allowed"),
    ("cgroup_parent", lambda m, c: _web(m).update(cgroup_parent="/"), "cgroup_parent"),
    ("devices", lambda m, c: _web(m).update(devices=[{"source": "/dev/sda"}]), "devices"),
    ("cap_add", lambda m, c: _web(m).update(cap_add=["SYS_ADMIN"]), "cap_add"),
    ("sysctls", lambda m, c: _web(m).update(sysctls={"a": "b"}), "sysctls"),
    ("volumes_from", lambda m, c: _web(m).update(volumes_from=["x"]), "volumes_from"),
    ("runtime", lambda m, c: _web(m).update(runtime="runc"), "runtime"),
    ("ports", lambda m, c: _web(m).update(ports=[{"target": 80, "published": "80"}]), "ports is not allowed"),
    ("external_links", lambda m, c: _web(m).update(external_links=["traefik"]), "external_links"),
    ("links", lambda m, c: _web(m).update(links=["db"]), "links"),
    ("container_name", lambda m, c: _web(m).update(container_name="traefik"), "container_name"),
    ("mac_address", lambda m, c: _web(m).update(mac_address="x"), "mac_address"),
    ("gpus", lambda m, c: _web(m).update(gpus="all"), "gpus"),
    ("network_mode host", lambda m, c: _web(m).update(network_mode="host"), "network_mode 'host'"),
    ("network_mode container", lambda m, c: _web(m).update(network_mode="container:traefik"), "network_mode"),
    ("network_mode foreign service", lambda m, c: _web(m).update(network_mode="service:nope"), "network_mode"),
    ("undeclared network", lambda m, c: _web(m)["networks"].update({"ephemeral-control": None}), "not project-local"),
    ("ipv4_address", lambda m, c: _web(m)["networks"].update({"back": {"ipv4_address": "10.0.0.2"}}), "ipv4_address is not allowed"),
    ("security_opt unconfined", lambda m, c: _web(m).update(security_opt=["seccomp=unconfined"]), "security_opt"),
    ("security_opt scalar", lambda m, c: _web(m).update(security_opt="apparmor=unconfined"), "security_opt"),
    ("oom_score_adj negative", lambda m, c: _web(m).update(oom_score_adj=-500), "oom_score_adj"),
    ("oom_kill_disable", lambda m, c: _web(m).update(oom_kill_disable=True), "oom_kill_disable"),
    ("shm_size huge", lambda m, c: _web(m).update(shm_size="1073741824"), "shm_size"),
    ("shm_size junk", lambda m, c: _web(m).update(shm_size="lots"), "shm_size"),
    ("host-gateway", lambda m, c: _web(m).update(extra_hosts=["h=host-gateway"]), "host-gateway"),
    ("traefik label hijack", lambda m, c: _web(m)["labels"].update({"traefik.http.routers.x.rule": "Host(`victim`)"}), "reserved"),
    ("ownership label forgery", lambda m, c: _web(m)["labels"].update({"ephemeral.repo": "victim/repo"}), "reserved"),
    ("compose label forgery", lambda m, c: _web(m)["labels"].update({"com.docker.compose.project": "x"}), "reserved"),
    ("build context escape", lambda m, c: _web(m)["build"].update(context=_escape_root(c)), "outside the checkout"),
    ("build context backend fs", lambda m, c: _web(m)["build"].update(context="/app/secrets"), "outside the checkout"),
    ("build context url", lambda m, c: _web(m)["build"].update(context="https://evil/x.git"), "outside the checkout"),
    ("dockerfile escape", lambda m, c: _web(m)["build"].update(dockerfile="../../etc/passwd"), "dockerfile"),
    ("dockerfile absolute", lambda m, c: _web(m)["build"].update(dockerfile="/etc/passwd"), "dockerfile"),
    ("build additional_contexts", lambda m, c: _web(m)["build"].update(additional_contexts={"x": "/"}), "additional_contexts"),
    ("build network", lambda m, c: _web(m)["build"].update(network="host"), "build.network"),
    ("build secrets", lambda m, c: _web(m)["build"].update(secrets=["s"]), "build.secrets"),
    ("build ssh", lambda m, c: _web(m)["build"].update(ssh=["default"]), "build.ssh"),
    ("build entitlements", lambda m, c: _web(m)["build"].update(entitlements=["security.insecure"]), "build.entitlements"),
    ("build privileged", lambda m, c: _web(m)["build"].update(privileged=True), "build.privileged"),
    ("cache_from local", lambda m, c: _web(m)["build"].update(cache_from=["type=local,src=/"]), "registry refs only"),
    ("build string", lambda m, c: _web(m).update(build="."), "not a valid build"),
    ("env_file escape", lambda m, c: m["services"]["db"].update(env_file=["/app/.env"]), "env_file"),
    ("env_file dict escape", lambda m, c: m["services"]["db"].update(env_file=[{"path": "/proc/self/environ"}]), "env_file"),
    ("memory over cap", lambda m, c: _web(m)["deploy"]["resources"]["limits"].update(memory="4294967296"), "exceeds"),
    ("cpus over cap", lambda m, c: _web(m)["deploy"]["resources"]["limits"].update(cpus=4), "exceeds"),
    ("pids over cap", lambda m, c: _web(m)["deploy"]["resources"]["limits"].update(pids=100000), "exceeds"),
    ("pids unlimited", lambda m, c: _web(m)["deploy"]["resources"]["limits"].update(pids=-1), "exceeds"),
    ("memory junk", lambda m, c: _web(m)["deploy"]["resources"]["limits"].update(memory="lots"), "invalid"),
    ("limit unknown key", lambda m, c: _web(m)["deploy"]["resources"]["limits"].update(devices=["x"]), "limits.devices"),
    ("reservations devices", lambda m, c: _web(m)["deploy"]["resources"].update(reservations={"devices": [{"driver": "nvidia"}]}), "reservations"),
    ("deploy placement constraints", lambda m, c: _web(m)["deploy"].update(placement={"constraints": ["x"]}), "deploy.placement"),
    ("deploy mode", lambda m, c: _web(m)["deploy"].update(mode="global"), "deploy.mode"),
    ("deploy scalar", lambda m, c: _web(m).update(deploy="x"), "deploy"),
    ("resources scalar", lambda m, c: _web(m).update(deploy={"resources": "x"}), "deploy.resources is not a mapping"),
    ("limits scalar", lambda m, c: _web(m).update(deploy={"resources": {"limits": "x"}}), "limits is not a mapping"),
    ("unknown top-level", lambda m, c: m.update(models={"x": {}}), "top-level models"),
]


@pytest.mark.parametrize(
    ("case", "mutate", "needle"), REJECTIONS, ids=[c[0] for c in REJECTIONS]
)
def test_rejections(checkout: Path, case: str, mutate, needle: str) -> None:
    assert needle in _violations(checkout, lambda m: mutate(m, checkout))


def test_symlinked_context_escape_is_rejected(checkout: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (checkout / "link").symlink_to(outside, target_is_directory=True)
    found = _violations(
        checkout, lambda m: _web(m)["build"].update(context=str(checkout / "link"))
    )
    assert "outside the checkout" in found


def test_allowed_variants(checkout: Path) -> None:
    model = _model(checkout)
    _web(model)["build"] = {
        "context": str(checkout / "web"),
        "dockerfile": str(checkout / "web" / "Dockerfile"),
        "args": {"A": "1"},
        "target": "prod",
        "labels": {"x": "y"},
        "cache_from": ["ghcr.io/o/r:cache", "type=registry,ref=ghcr.io/o/r"],
    }
    _web(model).update(
        network_mode=None,
        security_opt=["no-new-privileges:true"],
        oom_score_adj=10,
        read_only=True,
        cap_drop=["ALL"],
        labels={"ephemeral.web": "true", "ephemeral.port": "8080", "ephemeral.harden": "false"},
    )
    del _web(model)["network_mode"]
    model["services"]["sidecar"] = {
        "image": "busybox",
        "network_mode": "service:web",
        "volumes": [{"type": "volume", "target": "/anon"}],
    }
    model["services"]["isolated"] = {"image": "busybox", "network_mode": "none"}
    model["services"]["listy"] = {"image": "busybox", "networks": ["back"]}
    assert normalized_policy_violations(model, checkout) == []


def test_structural_garbage(checkout: Path) -> None:
    assert normalized_policy_violations([], checkout) == ["compose model is not a mapping"]  # type: ignore[arg-type]
    assert "defines no services" in normalized_policy_violations({"name": "p"}, checkout)[0]
    bad = {
        "name": "p",
        "services": {"a": "x", "b": {"image": "i", "networks": "x"}},
        "networks": [],
        "volumes": {"v": "x"},
    }
    text = "; ".join(normalized_policy_violations(bad, checkout))
    assert "service 'a' is not a mapping" in text
    assert "networks is not a mapping" in text
    assert "top-level networks is not a mapping" in text
    assert "volume 'v' is not a mapping" in text


def test_web_service_name_requires_exactly_one(checkout: Path) -> None:
    model = _model(checkout)
    assert web_service_name(model) == "web"
    none = copy.deepcopy(model)
    _web(none)["labels"] = {}
    with pytest.raises(DockerServiceError, match="found 0"):
        web_service_name(none)
    two = copy.deepcopy(model)
    two["services"]["db"]["labels"] = ["ephemeral.web=true"]
    with pytest.raises(DockerServiceError, match="found 2: db, web"):
        web_service_name(two)


def test_resolve_web_port_precedence() -> None:
    assert resolve_web_port({"labels": {"ephemeral.port": "8080"}, "expose": ["3000"]}, 1) == 8080
    assert resolve_web_port({"expose": ["9000/tcp", "3000", "4000-4005"]}, 1) == 3000
    assert resolve_web_port({}, 3000) == 3000
    with pytest.raises(DockerServiceError, match="invalid ephemeral.port"):
        resolve_web_port({"labels": {"ephemeral.port": "99999"}}, 1)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("512m", 512 * 1024**2), ("1g", 1024**3), ("268435456", 268435456),
     (1024, 1024), ("1.5k", 1536), ("64MiB", 64 * 1024**2), (None, None),
     (True, None), ("lots", None)],
)
def test_parse_size(raw: Any, expected: int | None) -> None:
    assert parse_size(raw) == expected

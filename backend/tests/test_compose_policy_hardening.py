"""S2/S3 probes: compose privilege-filter bypasses must be rejected.

Table-driven: each case is a minimal compose document plus a substring
the violation list must contain. Negative cases prove ordinary app stacks
(including testapp/docker-compose.yml) still pass.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from app.config import Settings
from app.services.docker import (
    DockerService,
    DockerServiceError,
    compose_privilege_violations,
)

TESTAPP_COMPOSE = (
    Path(__file__).resolve().parents[2] / "testapp" / "docker-compose.yml"
)


def _svc(**keys: Any) -> dict[str, Any]:
    """One-service document with the given service keys."""
    return {"services": {"app": {"image": "alpine", **keys}}}


REJECTED: list[tuple[str, dict[str, Any], str]] = [
    # 1. include (any form)
    ("include-list", {"include": ["other.yml"], **_svc()}, "include"),
    (
        "include-long",
        {"include": [{"path": "../x/compose.yml"}], **_svc()},
        "never inspected",
    ),
    # 2. extends from another file
    (
        "extends-file",
        _svc(extends={"file": "other.yml", "service": "base"}),
        "extends.file",
    ),
    # 3. interpolation in security-relevant keys
    (
        "interp-privileged",
        _svc(privileged="${P:-true}"),
        "variable interpolation is not allowed in privileged",
    ),
    (
        "interp-network-mode",
        _svc(network_mode="${NM}"),
        "variable interpolation is not allowed in network_mode",
    ),
    (
        "interp-volumes",
        _svc(volumes=["${HOME}:/h"]),
        "variable interpolation is not allowed in volumes",
    ),
    (
        "interp-build",
        _svc(build={"context": "${CTX}"}),
        "variable interpolation is not allowed in build",
    ),
    (
        "interp-pid",
        _svc(pid="$PIDMODE"),
        "variable interpolation is not allowed in pid",
    ),
    (
        "interp-top-level-networks",
        {**_svc(), "networks": {"n": {"name": "${N}"}}},
        "variable interpolation is not allowed in networks",
    ),
    # 4. bind mounts, relative or absolute
    ("bind-relative-dot", _svc(volumes=["./data:/data"]), "bind mounts are not allowed"),
    (
        "bind-relative-traversal",
        _svc(volumes=["../../../../etc:/h"]),
        "bind mounts are not allowed",
    ),
    ("bind-home", _svc(volumes=["~/.ssh:/s"]), "bind mounts are not allowed"),
    ("bind-subdir", _svc(volumes=["data/sub:/d"]), "bind mounts are not allowed"),
    ("bind-windows", _svc(volumes=["C:\\x:/y"]), "bind mounts are not allowed"),
    (
        "bind-long-relative",
        _svc(volumes=[{"type": "bind", "source": "../x", "target": "/x"}]),
        "bind mounts are not allowed",
    ),
    (
        "bind-long-untyped",
        _svc(volumes=[{"source": "/etc", "target": "/x"}]),
        "host path",
    ),
    (
        "mount-type-npipe",
        _svc(volumes=[{"type": "npipe", "source": "x", "target": "/x"}]),
        "mount type 'npipe'",
    ),
    ("bind-absolute", _svc(volumes=["/etc:/e"]), "host path"),
    ("bind-socket", _svc(volumes=["/var/run/docker.sock:/s"]), "docker.sock"),
    # 5. secrets / configs
    (
        "top-secrets-file",
        {**_svc(), "secrets": {"s": {"file": "/var/run/docker.sock"}}},
        "top-level secrets",
    ),
    (
        "top-configs-env",
        {**_svc(), "configs": {"c": {"environment": "GITHUB_WEBHOOK_SECRET"}}},
        "top-level configs",
    ),
    ("service-secrets", _svc(secrets=["s"]), "secrets/configs are host-backed"),
    ("service-configs", _svc(configs=["c"]), "secrets/configs are host-backed"),
    # 6. env_file outside the checkout
    ("env-file-absolute", _svc(env_file="/app/secrets/x.env"), "env_file"),
    ("env-file-traversal", _svc(env_file=["ok.env", "../x.env"]), "'../x.env'"),
    ("env-file-home", _svc(env_file="~/.env"), "outside the checkout"),
    (
        "env-file-dict",
        _svc(env_file=[{"path": "/etc/environment", "required": False}]),
        "/etc/environment",
    ),
    # 7. build
    ("build-string-absolute", _svc(build="/app"), "build context '/app'"),
    ("build-string-traversal", _svc(build="../.."), "outside the checkout"),
    (
        "build-context-traversal",
        _svc(build={"context": "sub/../../x"}),
        "build context",
    ),
    (
        "build-dockerfile-absolute",
        _svc(build={"context": ".", "dockerfile": "/etc/Dockerfile"}),
        "build dockerfile",
    ),
    (
        "build-dockerfile-traversal",
        _svc(build={"dockerfile": "../Dockerfile"}),
        "build dockerfile",
    ),
    *[
        (
            f"build-{key}",
            _svc(build={"context": ".", key: {"x": "y"}}),
            f"build.{key} is not allowed",
        )
        for key in (
            "additional_contexts",
            "network",
            "privileged",
            "entitlements",
            "secrets",
            "ssh",
            "extra_hosts",
        )
    ],
    ("build-invalid", _svc(build=42), "not a valid build definition"),
    # 8. ports
    ("ports", _svc(ports=["8080:80"]), "host port publishing is not allowed"),
    ("ports-long", _svc(ports=[{"target": 80, "published": 80}]), "ports"),
    # 9. ipc / uts
    ("ipc-host", _svc(ipc="host"), "ipc: host"),
    ("ipc-shareable", _svc(ipc="shareable"), "ipc: shareable"),
    ("ipc-container", _svc(ipc="container:traefik"), "ipc: container:traefik"),
    ("ipc-unknown-service", _svc(ipc="service:ghost"), "ipc: service:ghost"),
    ("uts-host", _svc(uts="host"), "uts: host"),
    # 10. security_opt
    ("secopt-seccomp", _svc(security_opt=["seccomp=unconfined"]), "security_opt"),
    ("secopt-apparmor", _svc(security_opt=["apparmor:unconfined"]), "apparmor"),
    ("secopt-label", _svc(security_opt=["label=disable"]), "label=disable"),
    (
        "secopt-systempaths",
        _svc(security_opt=["systempaths=unconfined"]),
        "unconfined",
    ),
    ("secopt-string", _svc(security_opt="seccomp:unconfined"), "seccomp"),
    # 11. other host-access keys
    ("sysctls", _svc(sysctls={"net.ipv4.ip_forward": 1}), "sysctls"),
    ("volumes-from", _svc(volumes_from=["traefik"]), "volumes_from"),
    ("runtime", _svc(runtime="runc-unsafe"), "runtime"),
    ("cgroup-parent", _svc(cgroup_parent="/"), "cgroup_parent"),
    ("device-cgroup-rules", _svc(device_cgroup_rules=["c 1:3 mr"]), "device_cgroup_rules"),
    ("gpus", _svc(gpus="all"), "gpus"),
    (
        "deploy-devices",
        _svc(
            deploy={
                "resources": {
                    "reservations": {"devices": [{"capabilities": ["gpu"]}]}
                }
            }
        ),
        "deploy.resources.reservations.devices",
    ),
    ("oom-kill-disable", _svc(oom_kill_disable=True), "oom_kill_disable"),
    ("external-links", _svc(external_links=["ephemeral-db:db"]), "external_links"),
    # 12. networks (S3)
    (
        "net-external-bool",
        {**_svc(), "networks": {"ctl": {"external": True}}},
        "external networks are not allowed",
    ),
    (
        "net-external-legacy",
        {**_svc(), "networks": {"ctl": {"external": {"name": "ephemeral-control"}}}},
        "external networks",
    ),
    (
        "net-external-string",
        {**_svc(), "networks": {"ctl": {"external": "true"}}},
        "external",
    ),
    (
        "net-reserved-name",
        {**_svc(), "networks": {"ctl": {"name": "ephemeral-control"}}},
        "reserved",
    ),
    (
        "net-explicit-name",
        {**_svc(), "networks": {"n": {"name": "someone_else_default"}}},
        "project-local",
    ),
    (
        "net-driver",
        {**_svc(), "networks": {"n": {"driver": "macvlan"}}},
        "driver: macvlan",
    ),
    (
        "net-driver-opts",
        {**_svc(), "networks": {"n": {"driver_opts": {"parent": "eth0"}}}},
        "driver_opts",
    ),
    ("net-not-mapping", {**_svc(), "networks": ["a"]}, "not a mapping"),
    (
        "net-entry-not-mapping",
        {**_svc(), "networks": {"n": "x"}},
        "network 'n': 'x' is not a mapping",
    ),
    (
        "vol-driver-opts-bind",
        {
            **_svc(volumes=["v:/v"]),
            "volumes": {
                "v": {"driver_opts": {"type": "none", "o": "bind", "device": "/"}}
            },
        },
        "driver_opts",
    ),
    (
        "vol-external",
        {**_svc(volumes=["v:/v"]), "volumes": {"v": {"external": True}}},
        "external volumes",
    ),
    (
        "vol-explicit-name",
        {**_svc(volumes=["v:/v"]), "volumes": {"v": {"name": "ephemeral_pgdata"}}},
        "reserved",
    ),
    ("network-mode-host", _svc(network_mode="host"), "network_mode: host"),
    (
        "network-mode-container",
        _svc(network_mode="container:ephemeral-db"),
        "network_mode: container:ephemeral-db",
    ),
    (
        "network-mode-unknown-service",
        _svc(network_mode="service:ghost"),
        "network_mode: service:ghost",
    ),
    ("network-mode-bridge", _svc(network_mode="bridge"), "network_mode: bridge"),
    (
        "service-network-undeclared",
        _svc(networks=["ephemeral-control"]),
        "'ephemeral-control' is not declared",
    ),
    (
        "service-network-undeclared-dict",
        _svc(networks={"ephemeral-proxy": {"aliases": ["x"]}}),
        "'ephemeral-proxy' is not declared",
    ),
    # string booleans and other namespace modes
    ("privileged-string", _svc(privileged="true"), "privileged: true"),
    ("privileged-yes", _svc(privileged="yes"), "privileged: yes"),
    ("privileged-int", _svc(privileged=1), "privileged: 1"),
    ("cgroup-host", _svc(cgroup="host"), "cgroup: host"),
    ("userns-host", _svc(userns_mode="host"), "userns_mode: host"),
    ("pid-host", _svc(pid="host"), "pid: host"),
    ("services-not-mapping", {"services": ["a"]}, "services: ['a'] is not a mapping"),
    ("service-not-mapping", {"services": {"a": "x"}}, "service 'a': 'x' is not a mapping"),
]


@pytest.mark.parametrize(
    ("document", "expected"),
    [pytest.param(doc, exp, id=case_id) for case_id, doc, exp in REJECTED],
)
def test_rejected(document: dict[str, Any], expected: str) -> None:
    violations = compose_privilege_violations(document)
    assert any(expected in v for v in violations), violations


ALLOWED: list[tuple[str, dict[str, Any]]] = [
    (
        "named-anon-tmpfs-volumes",
        {
            "services": {
                "db": {
                    "image": "postgres:16",
                    "volumes": [
                        "pgdata:/var/lib/postgresql/data",
                        "cache:/cache:ro",
                        "/anonymous",
                        {"type": "volume", "source": "pgdata", "target": "/x"},
                        {"type": "tmpfs", "target": "/run"},
                        {"target": "/untyped-anon"},
                    ],
                    "tmpfs": ["/tmp"],
                }
            },
            "volumes": {"pgdata": None, "cache": {"driver": "local"}},
        },
    ),
    (
        "same-file-extends-and-deps",
        {
            "x-common": {"restart": "unless-stopped"},
            "services": {
                "base": {"image": "alpine", "environment": {"A": "${A:-1}"}},
                "web": {
                    "extends": {"service": "base"},
                    "build": {
                        "context": "./web",
                        "dockerfile": "Dockerfile.prod",
                        "args": {"V": "1"},
                        "target": "prod",
                    },
                    "labels": ["ephemeral.web=true"],
                    "depends_on": {"base": {"condition": "service_healthy"}},
                    "healthcheck": {"test": ["CMD", "true"]},
                    "env_file": ["./.env", {"path": "web.env", "required": False}],
                    "expose": ["3000"],
                    "security_opt": ["no-new-privileges:true"],
                    "cap_drop": ["ALL"],
                    "privileged": False,
                    "oom_kill_disable": "false",
                },
                "worker": {"extends": "base", "pid": "private", "ipc": "private"},
            },
        },
    ),
    (
        "project-networks-and-service-modes",
        {
            "services": {
                "web": {"image": "a", "networks": ["front", "default"]},
                "db": {"image": "b", "networks": {"back": {"aliases": ["pg"]}}},
                "sidecar": {"image": "c", "network_mode": "service:web"},
                "isolated": {
                    "image": "d",
                    "network_mode": "none",
                    "ipc": "service:web",
                    "cgroup": "private",
                },
            },
            "networks": {
                "front": None,
                "back": {"driver": "bridge", "internal": True},
                "ext-false": {"external": False},
            },
        },
    ),
    ("remote-build-context", _svc(build="https://github.com/o/r.git#main")),
    ("empty-service", {"services": {"a": None}}),
]


@pytest.mark.parametrize(
    "document", [pytest.param(doc, id=case_id) for case_id, doc in ALLOWED]
)
def test_allowed(document: dict[str, Any]) -> None:
    assert compose_privilege_violations(document) == []


def test_testapp_compose_passes_filter() -> None:
    document = yaml.safe_load(TESTAPP_COMPOSE.read_text())
    assert (
        compose_privilege_violations(document, base_dir=TESTAPP_COMPOSE.parent)
        == []
    )


# --- symlink-aware containment (base_dir) -----------------------------------


def test_env_file_symlink_escaping_checkout_is_rejected(tmp_path: Path) -> None:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    (checkout / "app.env").symlink_to("/etc/hosts")
    violations = compose_privilege_violations(
        _svc(env_file="app.env"), base_dir=checkout
    )
    assert any("env_file 'app.env'" in v for v in violations), violations


def test_build_context_symlink_escaping_checkout_is_rejected(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    (checkout / "ctx").symlink_to(tmp_path)
    violations = compose_privilege_violations(
        _svc(build="ctx"), base_dir=checkout
    )
    assert any("build context 'ctx'" in v for v in violations), violations


def test_dockerfile_symlink_escaping_checkout_is_rejected(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "repo"
    (checkout / "web").mkdir(parents=True)
    (checkout / "web" / "Dockerfile").symlink_to("/etc/hosts")
    violations = compose_privilege_violations(
        _svc(build={"context": "web", "dockerfile": "Dockerfile"}),
        base_dir=checkout,
    )
    assert any("build dockerfile" in v for v in violations), violations


def test_in_checkout_paths_pass_with_base_dir(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "Dockerfile").write_text("FROM alpine\n")
    (tmp_path / ".env").write_text("A=1\n")
    document = _svc(
        build={"context": "web", "dockerfile": "Dockerfile"}, env_file=".env"
    )
    assert compose_privilege_violations(document, base_dir=tmp_path) == []


# --- end to end through the pipeline's prepare step --------------------------


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite:///test.db",
        github_app_id="12345",
        docker_host="unix:///var/run/docker.sock",
    )


def test_raw_pass_rejects_before_compose_runs(
    settings: Settings, tmp_path: Path
) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(
        "services:\n  web:\n    image: alpine\n    volumes: ['./x:/x']\n"
        "    ports: ['80:80']\n"
    )
    service = DockerService(settings=settings)
    with patch("app.services.docker.subprocess.run") as m:
        with pytest.raises(DockerServiceError) as exc_info:
            service._prepare_compose_sync(tmp_path, "proj", "a/b")
    m.assert_not_called()  # compose never resolved the hostile file
    message = str(exc_info.value)
    assert "./x:/x" in message  # raw entry kept
    assert "host port publishing" in message
    assert "bind mounts (absolute or relative)" in message


def test_trusted_repo_skips_hardened_filter(
    settings: Settings, tmp_path: Path
) -> None:
    settings.compose_trusted_repos = "owner/trusted"
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(
        "include: [other.yml]\nservices:\n  web:\n    image: alpine\n"
        "    ports: ['80:80']\n"
    )
    model = {
        "name": "proj",
        "services": {
            "web": {"image": "alpine", "ports": [{"published": "80"}],
                    "labels": {"ephemeral.web": "true"}}
        },
    }
    service = DockerService(settings=settings)
    with patch(
        "app.services.docker.subprocess.run",
        return_value=MagicMock(
            returncode=0, stdout=json.dumps(model).encode(), stderr=b""
        ),
    ) as m:
        compose, got = service._prepare_compose_sync(
            tmp_path, "proj", "owner/trusted", None, False
        )
    assert m.call_count == 1  # only `config`; neither policy pass rejected
    assert compose == compose_file and got == model

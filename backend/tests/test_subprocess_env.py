"""S1 regression: compose/git subprocesses never inherit backend secrets.

Compose interpolates ``${VAR}`` from its own process environment, so a PR
compose file with ``environment: [X=${GITHUB_WEBHOOK_SECRET}]`` received
the real secret while the subprocess inherited the backend env.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.config import Settings
from app.services import docker as docker_module
from app.services.docker import (
    SUBPROCESS_ENV_KEYS,
    DockerService,
    DockerServiceError,
    _subprocess_env,
)

SENTINEL = "sentinel-xyz"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite:///test.db",
        github_app_id="12345",
        docker_host="unix:///var/run/docker.sock",
    )


@pytest.fixture(autouse=True)
def _secret_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Path:
    """Backend env holds sentinels; subprocess HOME goes to tmp."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SENTINEL)
    monkeypatch.setenv("DATABASE_URL", f"postgresql://u:{SENTINEL}@db/x")
    monkeypatch.setenv("GITHUB_APP_ID", SENTINEL)
    home = tmp_path / "eph-home"
    monkeypatch.setattr(docker_module, "_SUBPROCESS_HOME", str(home))
    return home


def _assert_minimal(env: dict[str, str], settings: Settings, home: Path) -> None:
    assert set(env) == SUBPROCESS_ENV_KEYS
    assert all(SENTINEL not in value for value in env.values())
    assert env["HOME"] == str(home)
    assert env["DOCKER_HOST"] == settings.docker_host
    assert env["DOCKER_BUILDKIT"] == "1"
    assert env["COMPOSE_BAKE"] == "false"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_subprocess_env_is_minimal_and_creates_home(
    settings: Settings, _secret_env: Path
) -> None:
    env = _subprocess_env(settings)
    _assert_minimal(env, settings, _secret_env)
    assert env["PATH"] == os.environ["PATH"]
    assert _secret_env.is_dir()


def test_subprocess_env_defaults_path(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PATH", raising=False)
    assert _subprocess_env(settings)["PATH"].startswith("/usr/local/sbin")


SHA = "a" * 40


def _assert_minimal_git(env: dict[str, str], settings: Settings, home: Path) -> None:
    """git env = the minimal env + system-config off (+ env-only auth)."""
    extra = {"GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"}
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    _assert_minimal({k: v for k, v in env.items() if k not in extra}, settings, home)


def test_compose_steps_pass_minimal_env(
    settings: Settings, tmp_path: Path, _secret_env: Path
) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(
        "services:\n  web:\n    build: .\n"
        "    environment: ['X=${GITHUB_WEBHOOK_SECRET}']\n"
    )
    service = DockerService(settings=settings)
    service._client = MagicMock()  # Traefik detach before down (C2)
    with patch(
        "app.services.docker.subprocess.run",
        return_value=MagicMock(returncode=0, stdout=b"{}", stderr=b""),
    ) as m:
        service.normalize_compose("proj", compose_file, tmp_path)
        service._compose_build_sync("proj", [compose_file], tmp_path, None)
        service._compose_up_sync("proj", [compose_file], tmp_path, None, {})
        service.compose_down("proj")
    assert m.call_count == 5  # config, build, create, up, down
    for call in m.call_args_list:
        _assert_minimal(call.kwargs["env"], settings, _secret_env)


def test_fetch_passes_minimal_env(
    settings: Settings, tmp_path: Path, _secret_env: Path
) -> None:
    service = DockerService(settings=settings)
    dest = tmp_path / "repo"
    with patch(
        "app.services.docker.subprocess.run",
        return_value=MagicMock(returncode=0, stdout=f"{SHA}\n".encode(), stderr=b""),
    ) as m:
        assert service._fetch_pr_head_sync("o", "r", 3, SHA, dest) == dest
    init, fetch, rev_parse, checkout = (c.args[0] for c in m.call_args_list)
    assert init == ["git", "init", "-q", str(dest)]
    assert fetch == [
        "git", "-C", str(dest), "fetch", "--depth=1", "--no-tags",
        "https://github.com/o/r.git", "+refs/pull/3/head:refs/ephemeral/pr",
    ]
    assert rev_parse[-2:] == ["rev-parse", "refs/ephemeral/pr"]
    assert checkout[-2:] == ["--detach", "refs/ephemeral/pr"]
    for call in m.call_args_list:
        _assert_minimal_git(call.kwargs["env"], settings, _secret_env)


@pytest.mark.parametrize(
    ("owner", "sha", "match"),
    [("o", "-x", "must not start"), ("-o", SHA, "invalid repository"),
     ("o", "", "no head SHA")],
)
def test_fetch_refuses_option_like_input(
    settings: Settings, tmp_path: Path, owner: str, sha: str, match: str
) -> None:
    service = DockerService(settings=settings)
    with patch("app.services.docker.subprocess.run") as m:
        with pytest.raises(DockerServiceError, match=match):
            service._fetch_pr_head_sync(owner, "r", 1, sha, tmp_path / "r")
    m.assert_not_called()


@pytest.mark.parametrize(
    ("error", "match"),
    [
        (subprocess.TimeoutExpired(cmd=["git"], timeout=120), "timed out"),
        (OSError("git not found tok123"), "git not found"),
        (
            subprocess.CalledProcessError(
                128,
                ["git"],
                stderr=b"fatal: https://x-access-token:tok123@github.com/o/r",
            ),
            r"://\*\*\*@github.com",
        ),
    ],
)
def test_fetch_errors_are_wrapped(
    settings: Settings, tmp_path: Path, error: Exception, match: str
) -> None:
    service = DockerService(settings=settings)
    with patch("app.services.docker.subprocess.run", side_effect=error):
        with pytest.raises(DockerServiceError, match=match) as exc_info:
            service._fetch_pr_head_sync(
                "o", "r", 1, SHA, tmp_path / "r", token="tok123"
            )
    assert "tok123" not in str(exc_info.value)


def _stub_binary(bin_dir: Path, name: str, dump: Path) -> None:
    script = bin_dir / name
    script.write_text(
        f'#!/bin/sh\nenv >> "{dump}"\necho "--" >> "{dump}"\n'
        f'case "$*" in *rev-parse*) echo {SHA} ;; *config*) echo "{{}}" ;; esac\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _dumped_envs(dump: Path) -> list[dict[str, str]]:
    envs: list[dict[str, str]] = []
    for block in dump.read_text().split("--\n"):
        lines = [line for line in block.splitlines() if "=" in line]
        if lines:
            envs.append(dict(line.split("=", 1) for line in lines))
    return envs


def test_real_child_processes_never_see_secrets(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _secret_env: Path,
) -> None:
    """End to end: stub docker/git binaries dump the env they receive."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    dump = tmp_path / "env.txt"
    _stub_binary(bin_dir, "docker", dump)
    _stub_binary(bin_dir, "git", dump)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin:/bin")

    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("services:\n  web:\n    image: alpine\n")
    service = DockerService(settings=settings)
    service._client = MagicMock()  # Traefik detach before down (C2)
    service._fetch_pr_head_sync("o", "r", 1, SHA, tmp_path / "r", token="tok")
    service.normalize_compose("proj", compose_file, tmp_path)
    service._compose_build_sync("proj", [compose_file], tmp_path, None)
    service._compose_up_sync("proj", [compose_file], tmp_path, None, {})
    service.compose_down("proj")

    envs = _dumped_envs(dump)
    assert len(envs) == 9  # init, fetch, rev-parse, checkout, config, build, create, up, down
    for env in envs:
        assert SENTINEL not in "".join(env.values())
        assert "GITHUB_WEBHOOK_SECRET" not in env
        assert "DATABASE_URL" not in env
        assert env["HOME"] == str(_secret_env)


def test_cli_plugins_linked_without_docker_config(tmp_path, monkeypatch) -> None:
    """Isolated HOME still finds the user's compose plugin, never config.json."""
    from app.services import docker as docker_module

    real = tmp_path / "real"
    (real / ".docker" / "cli-plugins").mkdir(parents=True)
    (real / ".docker" / "config.json").write_text('{"auths": {"x": {}}}')
    iso = tmp_path / "iso"
    monkeypatch.setenv("HOME", str(real))
    monkeypatch.setattr(docker_module, "_SUBPROCESS_HOME", str(iso))

    env = docker_module._subprocess_env(docker_module.get_settings())

    assert env["HOME"] == str(iso)
    link = iso / ".docker" / "cli-plugins"
    assert link.is_symlink() and link.resolve() == (real / ".docker" / "cli-plugins").resolve()
    assert not (iso / ".docker" / "config.json").exists()
    docker_module._subprocess_env(docker_module.get_settings())  # idempotent


def test_cli_plugins_absent_is_noop(tmp_path, monkeypatch) -> None:
    from app.services import docker as docker_module

    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setattr(docker_module, "_SUBPROCESS_HOME", str(tmp_path / "iso"))
    docker_module._subprocess_env(docker_module.get_settings())
    assert not (tmp_path / "iso" / ".docker").exists()

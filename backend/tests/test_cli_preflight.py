"""Host CLI: preflight checks (W3.5), dedicated-host warning (W2.8),
dev/release compose-file selection (W3.3) and doctor's host checks.

All docker/git calls go through a stubbed ``capture``; nothing touches the
real daemon, ports or disk.
"""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
from collections import namedtuple
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
Usage = namedtuple("Usage", "total used free")
GB = 1024**3


def _load_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"ephemeral_cli_preflight_{id(tmp_path)}", REPO_ROOT / "installer" / "ephemeral-cli.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    repo = tmp_path / "ephemeral"
    repo.mkdir()
    (repo / "docker-compose.yml").write_text("services: {}\n")
    init = repo / "backend" / "app" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text('__version__ = "0.1.0"\n')
    monkeypatch.setattr(module, "REPO_DIR", repo)
    monkeypatch.setattr(module, "ENV_FILE", repo / ".env")
    monkeypatch.setattr(module, "COMPOSE_FILE", repo / "docker-compose.yml")
    for var in (
        "EPHEMERAL_DEV", "EPHEMERAL_INGRESS", "EPHEMERAL_VERSION", "EPHEMERAL_IMAGE",
        "EPHEMERAL_SKIP_PREFLIGHT", "EPHEMERAL_SKIP_HOST_WARNING", "COMPOSE_PROJECT_NAME",
        "GITHUB_WEBHOOK_SECRET",
    ):
        monkeypatch.delenv(var, raising=False)
    return module


@pytest.fixture
def cli(tmp_path, monkeypatch):
    return _load_cli(tmp_path, monkeypatch)


class FakeCapture:
    """Maps a command prefix (tuple) to (returncode, stdout)."""

    def __init__(self, table: dict[tuple[str, ...], tuple[int, str]] | None = None) -> None:
        self.table = dict(table or {})
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *cmd: str) -> tuple[int, str]:
        self.calls.append(cmd)
        for prefix in sorted(self.table, key=len, reverse=True):
            if cmd[: len(prefix)] == prefix:
                return self.table[prefix]
        return 0, ""


HEALTHY = {
    ("docker", "info"): (0, "27.5.1|Ubuntu 24.04.1 LTS|/var/lib/docker"),
    ("docker", "compose", "version"): (0, "2.29.7"),
}


def _host(cli, monkeypatch, table=None, *, free_gb=100, system="Linux", machine="x86_64",
          release="6.8.0-generic", ports_open=()):
    fake = FakeCapture({**HEALTHY, **(table or {})})
    monkeypatch.setattr(cli, "capture", fake)
    monkeypatch.setattr(cli.shutil, "disk_usage", lambda _p: Usage(500 * GB, 0, free_gb * GB))
    monkeypatch.setattr(cli.platform, "system", lambda: system)
    monkeypatch.setattr(cli.platform, "machine", lambda: machine)
    monkeypatch.setattr(cli.platform, "release", lambda: release)
    monkeypatch.setattr(cli, "port_in_use", lambda port: port in ports_open)
    for var in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_CURRENT_DESKTOP"):
        monkeypatch.delenv(var, raising=False)
    return fake


def _preflight(cli, *argv: str) -> int:
    parser = cli.build_parser()
    return cli.cmd_preflight(parser.parse_args(["preflight", *argv]))


# --- individual checks ----------------------------------------------------------


@pytest.mark.parametrize(
    ("system", "machine", "release", "docker_os", "status", "needle"),
    [
        ("Linux", "x86_64", "6.8.0", "Ubuntu 24.04", "ok", "Linux x86_64"),
        ("Linux", "amd64", "6.8.0", "Debian", "ok", "Linux amd64"),
        ("Darwin", "arm64", "24.0", "Docker Desktop", "warn", "Darwin / arm64"),
        ("Linux", "aarch64", "6.8.0", "Ubuntu", "warn", "aarch64"),
        ("Linux", "x86_64", "5.15.153.1-microsoft-standard-WSL2", "", "warn", "WSL"),
        ("Linux", "x86_64", "6.8.0", "Docker Desktop", "warn", "Docker Desktop"),
        ("Windows", "AMD64", "10", "", "warn", "Windows"),
    ],
)
def test_check_platform(cli, system, machine, release, docker_os, status, needle) -> None:
    result = cli.check_platform(system, machine, release, docker_os)
    assert result.status == status
    assert needle in result.detail
    if status == "warn":
        assert "best effort" in result.detail and "isolation" in result.detail
        assert result.fix


@pytest.mark.parametrize(
    ("server", "status"),
    [("24.0.0", "ok"), ("27.5.1", "ok"), ("28.1", "ok"), ("26.1.3-1ubuntu1", "ok"),
     ("23.0.6", "fail"), ("20.10.24+dfsg1", "fail"), ("weird", "fail")],
)
def test_check_docker_version(cli, server, status) -> None:
    result = cli.check_docker_version({"server_version": server, "operating_system": "", "root_dir": ""})
    assert result.status == status
    if status == "fail":
        assert "docs.docker.com" in result.fix


def test_check_docker_daemon_down(cli) -> None:
    result = cli.check_docker_version(None)
    assert result.status == "fail" and "not reachable" in result.detail
    assert "systemctl start docker" in result.fix


@pytest.mark.parametrize(
    ("rc", "out", "status"),
    [(0, "2.24.0", "ok"), (0, "v2.29.7", "ok"), (0, "5.4.0", "ok"),
     (0, "2.23.3", "fail"), (0, "1.29.2", "fail"), (1, "", "fail"), (0, "garbage", "fail")],
)
def test_check_compose_version(cli, monkeypatch, rc, out, status) -> None:
    monkeypatch.setattr(cli, "capture", FakeCapture({("docker", "compose"): (rc, out)}))
    result = cli.check_compose_version()
    assert result.status == status
    if status == "fail":
        assert "compose" in result.fix.lower()


def test_check_disk_uses_docker_root_when_present(cli, monkeypatch, tmp_path) -> None:
    seen: list[str] = []
    monkeypatch.setattr(
        cli.shutil, "disk_usage", lambda p: seen.append(p) or Usage(100 * GB, 0, 25 * GB)
    )
    assert cli.check_disk(str(tmp_path)).status == "ok"
    assert cli.check_disk("/does/not/exist/var/lib/docker").status == "ok"
    assert cli.check_disk("").status == "ok"
    assert seen == [str(tmp_path), "/", "/"]  # fallback to / (Docker Desktop VM path)


def test_check_disk_too_small(cli, monkeypatch) -> None:
    monkeypatch.setattr(cli.shutil, "disk_usage", lambda _p: Usage(100 * GB, 0, 19.5 * GB))
    result = cli.check_disk("/")
    assert result.status == "fail" and "need >= 20 GB" in result.detail
    assert "prune" in result.fix


def test_check_disk_unreadable(cli, monkeypatch) -> None:
    def boom(_p):
        raise OSError("nope")

    monkeypatch.setattr(cli.shutil, "disk_usage", boom)
    assert cli.check_disk("/").status == "fail"


class TestPorts:
    def test_free(self, cli, monkeypatch) -> None:
        _host(cli, monkeypatch)
        assert cli.check_ports("acme").status == "ok"

    def test_our_traefik_is_fine(self, cli, monkeypatch) -> None:
        _host(cli, monkeypatch, {("docker", "ps"): (0, "traefik|ephemeral")}, ports_open=(80, 443))
        result = cli.check_ports("acme")
        assert result.status == "ok" and "Ephemeral's Traefik" in result.detail

    def test_foreign_container_fails_in_acme(self, cli, monkeypatch) -> None:
        _host(cli, monkeypatch, {("docker", "ps"): (0, "nginx|webstack")})
        result = cli.check_ports("acme")
        assert result.status == "fail" and "container nginx" in result.detail
        assert "ss -ltnp" in result.fix

    @pytest.mark.parametrize("mode", ["local", "cloudflare-tunnel"])
    def test_host_process_only_warns_outside_acme(self, cli, monkeypatch, mode) -> None:
        _host(cli, monkeypatch, ports_open=(80,))
        result = cli.check_ports(mode)
        assert result.status == "warn" and "80 (a host process)" in result.detail
        assert "override" in result.fix

    def test_port_in_use_probe(self, cli) -> None:
        import socket

        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            assert cli.port_in_use(server.getsockname()[1]) is True
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            port = closed.getsockname()[1]
        assert cli.port_in_use(port) is False


class TestDedicatedHost:
    def test_clean_server_is_ok(self, cli, monkeypatch) -> None:
        _host(cli, monkeypatch, {("docker", "ps"): (0, "traefik|ephemeral||\nweb|ephemeral-pr-1-o-r-abc123||\n")})
        result = cli.check_dedicated_host("Linux", {})
        assert result.status == "ok"

    def test_other_containers_and_desktop_warn(self, cli, monkeypatch) -> None:
        rows = "\n".join(
            ["traefik|ephemeral||", "x|||true", "plex|media||", "db1|||", "a|b||", "c|d||"]
        )
        _host(cli, monkeypatch, {("docker", "ps"): (0, rows)})
        result = cli.check_dedicated_host("Linux", {"XDG_CURRENT_DESKTOP": "GNOME"})
        assert result.status == "warn"
        assert "XDG_CURRENT_DESKTOP=GNOME" in result.detail
        assert "4 other container(s) running (plex, db1, a ...)" in result.detail
        assert "SECURITY-MODEL" in result.fix

    @pytest.mark.parametrize("system", ["Darwin", "Windows"])
    def test_desktop_os(self, cli, monkeypatch, system) -> None:
        _host(cli, monkeypatch)
        assert cli.check_dedicated_host(system, {}).status == "warn"

    def test_compose_project_name_env(self, cli, monkeypatch) -> None:
        monkeypatch.setenv("COMPOSE_PROJECT_NAME", "Prod")
        _host(cli, monkeypatch, {("docker", "ps"): (0, "traefik|prod||")})
        assert cli.check_dedicated_host("Linux", {}).status == "ok"

    def test_skip_env(self, cli, monkeypatch) -> None:
        _host(cli, monkeypatch)
        assert cli.check_dedicated_host("Darwin", {"EPHEMERAL_SKIP_HOST_WARNING": "1"}) is None

    def test_shown_once(self, cli, monkeypatch, capsys) -> None:
        _host(cli, monkeypatch, system="Darwin", machine="arm64")
        assert _preflight(cli, "--only", "host", "--non-interactive") == 0
        assert "does not look dedicated" in capsys.readouterr().out
        state = cli.REPO_DIR / cli.STATE_DIR_NAME
        assert (state / cli.HOST_WARNING_MARKER).exists()
        assert (state / ".gitignore").read_text() == "*\n"  # never dirties the tree
        assert _preflight(cli, "--only", "host", "--non-interactive") == 0
        assert "does not look dedicated" not in capsys.readouterr().out

    def test_interactive_pause_and_abort(self, cli, monkeypatch) -> None:
        _host(cli, monkeypatch, system="Darwin", machine="arm64")
        monkeypatch.setattr(cli, "is_interactive", lambda: True)
        prompts: list[str] = []
        monkeypatch.setattr("builtins.input", lambda p: prompts.append(p) or "")
        assert _preflight(cli, "--only", "host") == 0
        assert prompts and "Ctrl-C" in prompts[0]

        (cli.REPO_DIR / cli.STATE_DIR_NAME / cli.HOST_WARNING_MARKER).unlink()

        def abort(_p):
            raise KeyboardInterrupt

        monkeypatch.setattr("builtins.input", abort)
        assert _preflight(cli, "--only", "host") == 130


# --- preflight command --------------------------------------------------------


def test_preflight_all_ok(cli, monkeypatch, capsys) -> None:
    fake = _host(cli, monkeypatch)
    assert _preflight(cli) == 0
    out = capsys.readouterr().out
    for name in ("platform", "docker", "compose", "disk", "ports", "dedicated host"):
        assert f"{name}:" in out
    assert "Fix:" not in out
    assert ("docker", "info", "--format", "{{.ServerVersion}}|{{.OperatingSystem}}|{{.DockerRootDir}}") in fake.calls


def test_preflight_hard_failure_prints_fixes(cli, monkeypatch, capsys) -> None:
    _host(cli, monkeypatch, {("docker", "info"): (0, "23.0.1|Ubuntu|/var/lib/docker")}, free_gb=5)
    assert _preflight(cli, "--only", "host") == 1
    out = capsys.readouterr().out
    assert out.count("Fix:") == 2
    assert "--skip-preflight" in out


@pytest.mark.parametrize("how", ["flag", "env"])
def test_preflight_warn_only(cli, monkeypatch, capsys, how) -> None:
    _host(cli, monkeypatch, {("docker", "info"): (1, "")}, free_gb=5)
    argv = ["--only", "host"]
    if how == "flag":
        argv.append("--warn-only")
    else:
        monkeypatch.setenv("EPHEMERAL_SKIP_PREFLIGHT", "1")
    assert _preflight(cli, *argv) == 0
    assert "(ignored: --skip-preflight)" in capsys.readouterr().out


def test_preflight_ports_reads_ingress_from_env_file(cli, monkeypatch) -> None:
    _host(cli, monkeypatch, {("docker", "ps"): (0, "caddy|web")})
    (cli.ENV_FILE).write_text("EPHEMERAL_INGRESS=acme\n")
    assert _preflight(cli, "--only", "ports") == 1
    (cli.ENV_FILE).write_text("EPHEMERAL_INGRESS=cloudflare-tunnel\n")
    assert _preflight(cli, "--only", "ports") == 0


def test_docker_info_unparseable(cli, monkeypatch) -> None:
    monkeypatch.setattr(cli, "capture", FakeCapture({("docker", "info"): (0, "no separators")}))
    assert cli.docker_info() is None


# --- doctor ---------------------------------------------------------------------


def _doctor(cli, monkeypatch, smoke_rc: int, *, json: bool = False) -> int:
    (cli.REPO_DIR / "scripts").mkdir(exist_ok=True)
    (cli.REPO_DIR / "scripts" / "smoke-check.sh").write_text("exit 0\n")
    monkeypatch.setattr(
        cli.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, smoke_rc)
    )
    return cli.cmd_doctor(argparse.Namespace(json=json, with_preview=False))


def test_doctor_adds_host_checks(cli, monkeypatch, capsys) -> None:
    _host(cli, monkeypatch, {("docker", "ps"): (0, "traefik|ephemeral")})
    assert _doctor(cli, monkeypatch, 0) == 0
    out = capsys.readouterr().out
    assert "Host checks" in out and "compose:" in out and "ports:" in out
    assert "dedicated host" not in out  # one-time install warning only


def test_doctor_host_failure_sets_exit_code(cli, monkeypatch) -> None:
    _host(cli, monkeypatch, free_gb=1)
    assert _doctor(cli, monkeypatch, 0) == 1


def test_doctor_smoke_code_wins(cli, monkeypatch) -> None:
    _host(cli, monkeypatch, free_gb=1)
    assert _doctor(cli, monkeypatch, 3) == 3


def test_doctor_json_skips_host_checks(cli, monkeypatch, capsys) -> None:
    fake = _host(cli, monkeypatch)
    assert _doctor(cli, monkeypatch, 0, json=True) == 0
    assert fake.calls == [] and "Host checks" not in capsys.readouterr().out


# --- dev / release compose selection ------------------------------------------


class TestComposeSelection:
    @pytest.fixture
    def dev_file(self, cli) -> Path:
        path = cli.REPO_DIR / "docker-compose.dev.yml"
        path.write_text("services: {}\n")
        (cli.REPO_DIR / ".git").mkdir()
        return path

    def _files(self, cli) -> list[str]:
        args = cli.compose_file_args()
        return [Path(a).name for a in args if a != "-f"]

    def test_release_tag_checkout_uses_published_image(self, cli, monkeypatch, dev_file) -> None:
        monkeypatch.setattr(cli, "capture", FakeCapture({("git",): (0, "v0.1.0\nnot-a-release")}))
        assert cli.dev_mode() == (False, "checkout is on release tag v0.1.0")
        assert self._files(cli) == ["docker-compose.yml"]

    def test_untagged_checkout_builds_locally(self, cli, monkeypatch, dev_file) -> None:
        monkeypatch.setattr(cli, "capture", FakeCapture({("git",): (0, "")}))
        assert cli.dev_mode() == (True, "checkout is not on a release tag")
        assert self._files(cli) == ["docker-compose.yml", "docker-compose.dev.yml"]

    def test_git_failure_counts_as_untagged(self, cli, monkeypatch, dev_file) -> None:
        monkeypatch.setattr(cli, "capture", FakeCapture({("git",): (128, "")}))
        assert cli.dev_mode()[0] is True

    @pytest.mark.parametrize(("value", "dev"), [("1", True), ("true", True), ("YES", True),
                                                ("0", False), ("false", False), ("no", False)])
    def test_env_forces_mode(self, cli, monkeypatch, dev_file, value, dev) -> None:
        fake = FakeCapture({("git",): (0, "v0.1.0")})
        monkeypatch.setattr(cli, "capture", fake)
        monkeypatch.setenv("EPHEMERAL_DEV", value)
        assert cli.dev_mode()[0] is dev
        assert fake.calls == []  # explicit setting: no git lookup

    def test_env_file_value(self, cli, monkeypatch, dev_file) -> None:
        monkeypatch.setattr(cli, "capture", FakeCapture({("git",): (0, "v0.1.0")}))
        cli.ENV_FILE.write_text("EPHEMERAL_DEV=1\n")
        assert cli.dev_mode() == (True, "EPHEMERAL_DEV=1")

    def test_unknown_value_falls_back_to_auto(self, cli, monkeypatch, dev_file) -> None:
        monkeypatch.setattr(cli, "capture", FakeCapture({("git",): (0, "v0.1.0")}))
        monkeypatch.setenv("EPHEMERAL_DEV", "maybe")
        assert cli.dev_mode()[0] is False

    def test_not_a_git_checkout_is_release(self, cli, monkeypatch, dev_file) -> None:
        (cli.REPO_DIR / ".git").rmdir()
        assert cli.dev_mode() == (False, "not a git checkout")

    def test_missing_dev_file_is_release(self, cli, monkeypatch) -> None:
        monkeypatch.setenv("EPHEMERAL_DEV", "1")
        assert cli.dev_mode() == (False, "docker-compose.dev.yml is missing")

    def test_operator_override_comes_last(self, cli, monkeypatch, dev_file) -> None:
        (cli.REPO_DIR / "docker-compose.override.yml").write_text("services: {}\n")
        monkeypatch.setenv("EPHEMERAL_DEV", "1")
        assert self._files(cli) == [
            "docker-compose.yml", "docker-compose.dev.yml", "docker-compose.override.yml",
        ]

    def test_help_documents_the_rule(self, cli, capsys) -> None:
        with pytest.raises(SystemExit):
            cli.main(["--help"])
        out = capsys.readouterr().out
        assert "Compose files:" in out and "EPHEMERAL_DEV=1" in out
        assert "not a release tag" in out


class TestDescribeBackendSource:
    def test_release_mode_names_the_image(self, cli, monkeypatch, capsys) -> None:
        assert cli.backend_image() == "ghcr.io/jkerketta/ephemeral-backend:0.1.0"
        cli.describe_backend_source()
        assert "ghcr.io/jkerketta/ephemeral-backend:0.1.0" in capsys.readouterr().out

    def test_stale_pinned_version_warns(self, cli, capsys) -> None:
        cli.ENV_FILE.write_text("EPHEMERAL_VERSION=0.0.9\nEPHEMERAL_IMAGE=registry.example/eph\n")
        cli.describe_backend_source()
        out = capsys.readouterr().out
        assert "registry.example/eph:0.0.9" in out
        assert "ephemeral update --to v0.1.0" in out

    def test_dev_mode(self, cli, monkeypatch, capsys) -> None:
        (cli.REPO_DIR / "docker-compose.dev.yml").write_text("services: {}\n")
        monkeypatch.setenv("EPHEMERAL_DEV", "1")
        cli.describe_backend_source()
        assert "Dev mode (EPHEMERAL_DEV=1)" in capsys.readouterr().out

    def test_start_reports_source(self, cli, monkeypatch, capsys) -> None:
        cli.ENV_FILE.write_text("GITHUB_WEBHOOK_SECRET=x\n")
        monkeypatch.setattr(cli, "require_docker_running", lambda: None)
        monkeypatch.setattr(
            cli, "run_compose", lambda *a, **k: subprocess.CompletedProcess(a, 0)
        )
        monkeypatch.setattr(cli, "wait_for_health", lambda _t: True)
        cli.cmd_start(argparse.Namespace(build=False))
        assert "Backend image:" in capsys.readouterr().out


def test_run_compose_env_overlay(cli, monkeypatch) -> None:
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setenv("SOME_OUTER", "kept")
    cli.run_compose("pull", env={"EPHEMERAL_VERSION": "0.2.0"})
    assert seen["env"]["EPHEMERAL_VERSION"] == "0.2.0"
    assert seen["env"]["SOME_OUTER"] == "kept"
    seen.clear()
    cli.run_compose("ps")
    assert "env" not in seen  # plain inheritance otherwise

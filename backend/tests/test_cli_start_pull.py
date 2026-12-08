"""``ephemeral start`` image sourcing (C1), ``init --port`` and CLI wiring.

Release mode pulls every image before ``up`` so a tag planted in the local
image store never shadows the registry image; a failed pull only continues
(with a warning) when every image is already on the host. Dev mode builds
the backend instead of pulling.
"""

from __future__ import annotations

import argparse
import socket
import subprocess
from pathlib import Path
from types import ModuleType

import pytest
from test_cli_init import CONVERSION
from test_installer_gate import _load_cli, _write_ingress_env

PULL = ("pull", "--ignore-buildable")


class Recorder:
    def __init__(self, pull_rc: int = 0) -> None:
        self.calls: list[tuple] = []
        self.pull_rc = pull_rc

    def __call__(self, *args: str, **_kw: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        rc = self.pull_rc if "pull" in args else 0
        return subprocess.CompletedProcess(args, rc)


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = _load_cli(tmp_path, monkeypatch)
    _write_ingress_env(tmp_path)
    monkeypatch.delenv("EPHEMERAL_DEV", raising=False)
    return module


def _fake_capture(images: list[str] | None, present: set[str]):  # type: ignore[no-untyped-def]
    seen: list[tuple] = []

    def capture(*cmd: str) -> tuple[int, str]:
        seen.append(cmd)
        if cmd[-2:] == ("config", "--images"):
            return (0, "\n".join(images)) if images is not None else (1, "")
        if cmd[1:3] == ("image", "inspect"):
            return (0, "[]") if cmd[3] in present else (1, "")
        return 0, ""

    return capture, seen


IMAGES = ["ghcr.io/jkerketta/ephemeral-backend:0.1.0", "traefik:v3.7.13@sha256:" + "a" * 64]


def test_release_start_pulls_before_up(cli, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    rec = Recorder()
    monkeypatch.setattr(cli, "run_compose", rec)
    cli.cmd_start(argparse.Namespace(build=False))
    assert rec.calls == [PULL, ("up", "-d")]
    assert "Pulling the release images" in capsys.readouterr().out


def test_failed_pull_with_every_image_local_warns_and_continues(
    cli, monkeypatch, capsys  # type: ignore[no-untyped-def]
) -> None:
    rec = Recorder(pull_rc=1)
    monkeypatch.setattr(cli, "run_compose", rec)
    capture, _ = _fake_capture(IMAGES, set(IMAGES))
    monkeypatch.setattr(cli, "capture", capture)
    cli.cmd_start(argparse.Namespace(build=False))
    assert rec.calls == [PULL, ("up", "-d")]
    out = capsys.readouterr().out  # warn() prints to stdout
    assert "Could not pull" in out and "NOT re-checked" in out


def test_failed_pull_with_a_missing_image_is_fatal(cli, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    rec = Recorder(pull_rc=1)
    monkeypatch.setattr(cli, "run_compose", rec)
    capture, seen = _fake_capture(IMAGES, {IMAGES[1]})
    monkeypatch.setattr(cli, "capture", capture)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_start(argparse.Namespace(build=False))
    assert exc.value.code == 1
    assert rec.calls == [PULL], "must not start after a failed pull"
    err = capsys.readouterr().err
    assert IMAGES[0] in err and "ephemeral start" in err
    assert ("docker", "image", "inspect", IMAGES[0]) in seen


def test_failed_pull_when_images_cannot_be_listed_is_fatal(cli, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    rec = Recorder(pull_rc=1)
    monkeypatch.setattr(cli, "run_compose", rec)
    capture, _ = _fake_capture(None, set())
    monkeypatch.setattr(cli, "capture", capture)
    with pytest.raises(SystemExit):
        cli.cmd_start(argparse.Namespace(build=False))
    assert rec.calls == [PULL]


def test_stack_images_uses_the_same_compose_files(cli, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    capture, seen = _fake_capture(["b", "a", "a", ""], set())
    monkeypatch.setattr(cli, "capture", capture)
    assert cli.stack_images() == ["a", "b"]
    cmd = seen[0]
    assert cmd[:2] == ("docker", "compose") and "-f" in cmd
    assert cmd[-2:] == ("config", "--images")


def test_dev_mode_builds_instead_of_pulling(cli, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    (cli.REPO_DIR / "docker-compose.dev.yml").write_text("services: {}\n")
    monkeypatch.setenv("EPHEMERAL_DEV", "1")
    rec = Recorder()
    monkeypatch.setattr(cli, "run_compose", rec)
    cli.cmd_start(argparse.Namespace(build=False))
    assert rec.calls == [("up", "-d", "--build")]
    assert "pull" not in str(rec.calls)


def test_start_message_lists_the_egress_guard(cli, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(cli, "run_compose", Recorder())
    cli.cmd_start(argparse.Namespace(build=False))
    assert "traefik, ephemeral, egress-guard, db" in capsys.readouterr().out


def test_logs_knows_the_egress_guard_service(cli, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    rec = Recorder()
    monkeypatch.setattr(cli, "run_compose", rec)
    assert cli.main(["logs", "egress-guard"]) == 0
    assert rec.calls == [("logs", "--follow", "--tail=100", "egress-guard")]
    assert "not a known service" not in capsys.readouterr().out
    cli.main(["logs", "bogus"])
    assert "egress-guard" in capsys.readouterr().out  # listed among the known ones


# --- init --port ------------------------------------------------------------


def _fake_flow(seen: dict):  # type: ignore[no-untyped-def]
    def flow(manifest_for, *, org, open_browser, port=0, on_ready=None, **_kw):  # type: ignore[no-untyped-def]
        seen["port"] = port
        manifest_for("http://127.0.0.1:1/callback")
        if on_ready is not None:
            on_ready(f"http://127.0.0.1:{port or 54321}/")
        return dict(CONVERSION)

    return flow


def test_init_port_is_passed_and_ssh_hint_printed(cli, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    seen: dict = {}
    monkeypatch.setattr(cli, "run_manifest_flow", _fake_flow(seen))
    monkeypatch.setattr(cli.getpass, "getuser", lambda: "ops")
    monkeypatch.setattr(cli.socket, "gethostname", lambda: "vm1")
    args = ["init", "--webhook-host", "hooks.example.com", "--no-browser", "--port", "8765"]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert seen["port"] == 8765
    assert "ssh -L 8765:127.0.0.1:8765 ops@vm1" in out
    assert "--port 8765 to keep" not in out


def test_init_random_port_hint_names_the_bound_port(cli, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    seen: dict = {}
    monkeypatch.setattr(cli, "run_manifest_flow", _fake_flow(seen))
    assert cli.main(["init", "--webhook-host", "hooks.example.com", "--no-browser"]) == 0
    out = capsys.readouterr().out
    assert seen["port"] == 0
    assert "ssh -L 54321:127.0.0.1:54321 " in out
    assert "pass --port 54321" in out


@pytest.mark.parametrize("port", ["-1", "70000"])
def test_init_rejects_bad_ports(cli, monkeypatch, port: str) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(cli, "run_manifest_flow", lambda *a, **k: pytest.fail("no flow"))
    with pytest.raises(SystemExit):
        cli.main(["init", "--webhook-host", "hooks.example.com", "--port", port])


def test_ssh_hint_survives_a_missing_user(cli, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def boom() -> str:
        raise KeyError("no passwd entry")

    monkeypatch.setattr(cli.getpass, "getuser", boom)
    monkeypatch.setattr(cli.socket, "gethostname", lambda: "")
    assert cli.ssh_forward_hint(9000) == "ssh -L 9000:127.0.0.1:9000 user@host"


def test_manifest_flow_binds_the_requested_port(cli) -> None:  # type: ignore[no-untyped-def]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    ready: list[str] = []
    with pytest.raises(TimeoutError):
        cli.run_manifest_flow(
            lambda redirect: {"redirect_url": redirect},
            open_browser=None,
            timeout=0.2,
            port=port,
            on_ready=ready.append,
        )
    assert ready == [f"http://127.0.0.1:{port}/"]

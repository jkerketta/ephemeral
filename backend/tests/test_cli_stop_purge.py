"""``ephemeral stop [--purge]`` (PRD W2.2): the egress guard's rules stay
in place on a plain stop and are removed only with --purge."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def _load_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        f"ephemeral_cli_purge_{id(tmp_path)}", repo_root / "installer" / "ephemeral-cli.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REPO_DIR", tmp_path)
    monkeypatch.setattr(module, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(module, "COMPOSE_FILE", tmp_path / "docker-compose.yml")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    monkeypatch.delenv("EPHEMERAL_INGRESS", raising=False)
    monkeypatch.setattr(module, "require_docker_running", lambda: None)
    return module


class Recorder:
    def __init__(self, codes: dict[str, int] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.codes = codes or {}

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(cmd))
        code = next((c for word, c in self.codes.items() if word in cmd), 0)
        if kwargs.get("check") and code:
            raise subprocess.CalledProcessError(code, cmd)
        return subprocess.CompletedProcess(cmd, code)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    return _load_cli(tmp_path, monkeypatch)


def test_stop_keeps_guard_rules(cli, monkeypatch, capsys) -> None:
    rec = Recorder()
    monkeypatch.setattr(cli.subprocess, "run", rec)
    assert cli.main(["stop"]) == 0
    assert len(rec.calls) == 1
    assert rec.calls[0][-1] == "down"
    assert "stop --purge" in capsys.readouterr().out


def test_stop_purge_stops_guard_then_purges_then_downs(cli, monkeypatch) -> None:
    rec = Recorder()
    monkeypatch.setattr(cli.subprocess, "run", rec)
    assert cli.main(["stop", "--purge"]) == 0
    stop, purge, down = rec.calls
    assert stop[-2:] == ["stop", "egress-guard"]
    assert purge[:2] == ["docker", "compose"]
    assert purge[purge.index("run"):] == [
        "run", "--rm", "--no-deps", "-T", "egress-guard", "/app/guard/egress-guard.sh", "purge",
    ]
    assert down[-1] == "down"


def test_stop_purge_keeps_profile(cli, monkeypatch, tmp_path) -> None:
    (tmp_path / ".env").write_text("EPHEMERAL_INGRESS=cloudflare-tunnel\n")
    rec = Recorder()
    monkeypatch.setattr(cli.subprocess, "run", rec)
    cli.main(["stop", "--purge"])
    for call in rec.calls:
        assert call[call.index("--profile") + 1] == "cloudflare"


def test_stop_purge_failure_still_stops_and_is_reported(cli, monkeypatch, capsys) -> None:
    rec = Recorder({"purge": 3})
    monkeypatch.setattr(cli.subprocess, "run", rec)
    with pytest.raises(SystemExit) as exc:
        cli.main(["stop", "--purge"])
    assert exc.value.code == 1
    assert rec.calls[-1][-1] == "down"
    assert "Could not remove the egress guard's firewall rules" in capsys.readouterr().err


def test_stop_purge_aborts_when_guard_stop_fails(cli, monkeypatch) -> None:
    rec = Recorder({"egress-guard": 2})
    monkeypatch.setattr(cli.subprocess, "run", rec)
    with pytest.raises(SystemExit) as exc:
        cli.main(["stop", "--purge"])
    assert exc.value.code == 2
    assert len(rec.calls) == 1  # the guard may still be running: no purge

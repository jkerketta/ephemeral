"""Host CLI operator commands (C5): admin passthrough, logs --preview,
update, doctor. The CLI is stdlib-only and imports nothing from the
backend, so its preview naming is pinned to the backend's here."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from app.services.github import _stack_project, preview_scope


def _load_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        f"ephemeral_cli_cmds_{id(tmp_path)}", repo_root / "installer" / "ephemeral-cli.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REPO_DIR", tmp_path)
    monkeypatch.setattr(module, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(module, "COMPOSE_FILE", tmp_path / "docker-compose.yml")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    for var in (
        "GITHUB_WEBHOOK_SECRET",
        "EPHEMERAL_INGRESS",
        "CLOUDFLARE_TUNNEL_TOKEN",
        "ACME_EMAIL",
        "EPHEMERAL_TUNNEL_HOST",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(module, "require_docker_running", lambda: None)
    return module


class Recorder:
    def __init__(self, returncode: int = 0) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.returncode = returncode

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if kwargs.get("check") and self.returncode:
            raise subprocess.CalledProcessError(self.returncode, cmd)
        return subprocess.CompletedProcess(cmd, self.returncode)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    return _load_cli(tmp_path, monkeypatch)


@pytest.fixture
def rec(cli, monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(cli.subprocess, "run", recorder)
    return recorder


TRICKY_REPOS = [
    "octo/app",
    "Octo/App",
    "OCTO/APP",
    "my_org/My.Repo",
    "a/bc",
    "ab/c",
    "---/___",
    "x/" + "very-long-repository-name-that-exceeds-twenty",
    "org-with-trailing-/repo-",
    "UPPER_case.dots/a--b__c",
    "o/r.",
    "1/2",
    "ünïcode/répo",
    "e2e/app",
]


@pytest.mark.parametrize("repo", TRICKY_REPOS)
def test_cli_preview_scope_matches_backend(cli, repo) -> None:
    assert cli.preview_scope(repo) == preview_scope(repo)
    assert cli.preview_project(repo, 42) == _stack_project(repo, 42)


@pytest.mark.parametrize(
    ("argv", "admin_args"),
    [
        (["previews"], ["previews"]),
        (["previews", "--json"], ["previews", "--json"]),
        (["destroy", "acme/web", "7"], ["destroy", "acme/web", "7"]),
        (["rebuild", "acme/web", "7"], ["rebuild", "acme/web", "7"]),
        (["jobs"], ["jobs"]),
        (["jobs", "--json", "--limit", "5"], ["jobs", "--json", "--limit", "5"]),
        (["reconcile"], ["reconcile"]),
    ],
)
def test_admin_passthrough(cli, rec, argv, admin_args) -> None:
    assert cli.main(argv) == 0
    cmd, kwargs = rec.calls[-1]
    assert cmd[:2] == ["docker", "compose"]
    tail = cmd[cmd.index("exec"):]
    assert tail == ["exec", "-T", "ephemeral", "python", "-m", "app.admin", *admin_args]
    assert "--profile" not in cmd


def test_admin_passthrough_respects_override_and_profile(cli, rec, tmp_path) -> None:
    (tmp_path / "docker-compose.override.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("EPHEMERAL_INGRESS=cloudflare-tunnel\n")
    cli.main(["previews"])
    cmd, _ = rec.calls[-1]
    assert cmd.count("-f") == 2
    assert cmd[cmd.index("--profile") + 1] == "cloudflare"


def test_admin_exit_code_passes_through(cli, monkeypatch) -> None:
    monkeypatch.setattr(cli.subprocess, "run", Recorder(returncode=1))
    with pytest.raises(SystemExit) as exc:
        cli.main(["rebuild", "acme/web", "99"])
    assert exc.value.code == 1


def test_logs_preview_uses_backend_project_name(cli, rec) -> None:
    cli.main(["logs", "--preview", "Acme/Web", "12"])
    cmd, kwargs = rec.calls[-1]
    assert cmd == [
        "docker", "compose", "-p", _stack_project("Acme/Web", 12),
        "logs", "--follow", "--tail=100",
    ]
    # Never from the repo dir: compose would load the stack's file.
    assert kwargs["cwd"] != str(cli.REPO_DIR)


@pytest.mark.parametrize("argv", [["logs", "--preview", "noslash", "1"], ["logs", "--preview", "a/b", "x"]])
def test_logs_preview_rejects_bad_input(cli, rec, argv) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 1
    assert rec.calls == []


def test_logs_preview_failure_exit_code(cli, monkeypatch) -> None:
    monkeypatch.setattr(cli.subprocess, "run", Recorder(returncode=3))
    with pytest.raises(SystemExit) as exc:
        cli.main(["logs", "--preview", "a/b", "1"])
    assert exc.value.code == 3


def test_update_pulls_then_rebuilds_then_waits(cli, rec, monkeypatch, tmp_path) -> None:
    (tmp_path / ".env").write_text("GITHUB_WEBHOOK_SECRET=s3cret\n")
    monkeypatch.setattr(cli, "wait_for_health", lambda _t: True)
    assert cli.main(["update"]) == 0
    pull, up = rec.calls[0][0], rec.calls[1][0]
    assert pull == ["git", "-C", str(tmp_path), "pull", "--ff-only"]
    assert up[-3:] == ["up", "-d", "--build"]


def test_update_stops_when_pull_fails(cli, monkeypatch, tmp_path) -> None:
    (tmp_path / ".env").write_text("GITHUB_WEBHOOK_SECRET=s3cret\n")
    recorder = Recorder(returncode=1)
    monkeypatch.setattr(cli.subprocess, "run", recorder)
    with pytest.raises(SystemExit):
        cli.main(["update"])
    assert len(recorder.calls) == 1  # no compose up after a failed pull


def test_update_refuses_without_secret(cli, rec) -> None:
    with pytest.raises(SystemExit):
        cli.main(["update"])
    assert rec.calls == []


def test_update_unhealthy_fails(cli, rec, monkeypatch, tmp_path) -> None:
    (tmp_path / ".env").write_text("GITHUB_WEBHOOK_SECRET=s3cret\n")
    monkeypatch.setattr(cli, "wait_for_health", lambda _t: False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["update"])
    assert exc.value.code == 1


def test_doctor_runs_smoke_check_and_returns_its_code(cli, monkeypatch, tmp_path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "smoke-check.sh").write_text("exit 0\n")
    recorder = Recorder(returncode=4)
    monkeypatch.setattr(cli.subprocess, "run", recorder)
    assert cli.main(["doctor", "--json", "--with-preview"]) == 4
    cmd, kwargs = recorder.calls[0]
    assert cmd == ["bash", str(tmp_path / "scripts" / "smoke-check.sh"), "--json", "--with-preview"]
    assert kwargs["check"] is False


def test_doctor_missing_script(cli, rec) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor"])
    assert exc.value.code == 1


def test_doctor_real_script_exit_code(cli, tmp_path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "smoke-check.sh").write_text("exit 7\n")
    assert cli.main(["doctor"]) == 7

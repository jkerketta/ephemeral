"""``ephemeral update`` moves between release tags (W3.6), never main.

Every git and docker call is stubbed by FakeShell; nothing touches the
real checkout or daemon.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_version(repo: Path, version: str) -> None:
    init = repo / "backend" / "app" / "__init__.py"
    init.parent.mkdir(parents=True, exist_ok=True)
    init.write_text(f'"""pkg."""\n\n__version__ = "{version}"\n')


def _load_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"ephemeral_cli_update_{id(tmp_path)}", REPO_ROOT / "installer" / "ephemeral-cli.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REPO_DIR", tmp_path)
    monkeypatch.setattr(module, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(module, "COMPOSE_FILE", tmp_path / "docker-compose.yml")
    for var in (
        "GITHUB_WEBHOOK_SECRET", "EPHEMERAL_INGRESS", "CLOUDFLARE_TUNNEL_TOKEN",
        "ACME_EMAIL", "EPHEMERAL_TUNNEL_HOST", "EPHEMERAL_DEV", "EPHEMERAL_VERSION",
        "EPHEMERAL_IMAGE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(module, "require_docker_running", lambda: None)
    monkeypatch.setattr(module, "wait_for_health", lambda _t: True)
    return module


class FakeShell:
    """Stands in for subprocess.run: a tiny git + docker compose model."""

    def __init__(self, repo: Path, *, tags: list[str], head_tag: str | None = None,
                 branch: str = "", dirty: str = "") -> None:
        self.repo = repo
        self.tags = tags
        self.head_tag = head_tag
        self.branch = branch
        self.dirty = dirty
        self.fail: set[str] = set()  # e.g. {"fetch", "pull", "build", "up"}
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def git_calls(self, sub: str) -> list[list[str]]:
        return [c for c, _ in self.calls if c[:1] == ["git"] and sub in c]

    def compose_calls(self) -> list[tuple[list[str], dict[str, Any]]]:
        return [(c, k) for c, k in self.calls if c[:2] == ["docker", "compose"]]

    def _result(self, cmd, kwargs, rc: int, out: str = ""):
        if kwargs.get("check") and rc:
            raise subprocess.CalledProcessError(rc, cmd)
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

    def __call__(self, cmd, **kwargs):
        cmd = list(cmd)
        self.calls.append((cmd, kwargs))
        if cmd[0] == "git":
            args = [a for a in cmd[3:] if a not in ("-c", "advice.detachedHead=false")]
            sub = args[0]
            if sub == "status":
                return self._result(cmd, kwargs, 0, self.dirty)
            if sub == "fetch":
                return self._result(cmd, kwargs, 1 if "fetch" in self.fail else 0)
            if sub == "tag" and "--points-at" in args:
                return self._result(cmd, kwargs, 0, self.head_tag or "")
            if sub == "tag":
                return self._result(cmd, kwargs, 0, "\n".join(self.tags))
            if sub == "rev-parse":
                return self._result(cmd, kwargs, 0, "0123456789abcdef0123")
            if sub == "symbolic-ref":
                return self._result(cmd, kwargs, 0 if self.branch else 1, self.branch)
            if sub == "checkout":
                ref = args[-1]
                if ref in self.tags:
                    self.head_tag = ref
                    _write_version(self.repo, ref[1:])
                else:  # restoring a branch / commit
                    self.head_tag = None
                return self._result(cmd, kwargs, 0)
            raise AssertionError(f"unexpected git call {cmd}")
        if cmd[:2] == ["docker", "compose"]:
            verb = next(a for a in cmd[2:] if a in ("pull", "build", "up"))
            return self._result(cmd, kwargs, 1 if verb in self.fail else 0)
        raise AssertionError(f"unexpected call {cmd}")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    (tmp_path / "docker-compose.dev.yml").write_text("services: {}\n")
    (tmp_path / ".env").write_text("GITHUB_WEBHOOK_SECRET=s3cret\n")
    _write_version(tmp_path, "0.1.0")
    return tmp_path


@pytest.fixture
def cli(repo, monkeypatch):
    return _load_cli(repo, monkeypatch)


def _shell(cli, monkeypatch, repo, **kwargs) -> FakeShell:
    shell = FakeShell(repo, **kwargs)
    monkeypatch.setattr(cli.subprocess, "run", shell)
    return shell


def _env_version(repo: Path) -> str | None:
    for line in (repo / ".env").read_text().splitlines():
        if line.startswith("EPHEMERAL_VERSION="):
            return line.partition("=")[2]
    return None


# --- tag selection ----------------------------------------------------------


@pytest.mark.parametrize(
    ("tags", "kwargs", "expected"),
    [
        (["v0.1.0", "v0.2.0", "v0.10.0", "v0.9.9"], {}, "v0.10.0"),
        (["v0.1.0", "v0.2.0-rc.1"], {}, "v0.1.0"),
        (["v0.1.0", "v0.2.0-rc.1"], {"pre": True}, "v0.2.0-rc.1"),
        (["v0.2.0-rc.1", "v0.2.0", "v0.2.0-rc.2"], {"pre": True}, "v0.2.0"),
        (["v0.2.0-rc.2", "v0.2.0-rc.10"], {"pre": True}, "v0.2.0-rc.10"),
        (["v0.2.0-alpha", "v0.2.0-alpha.1", "v0.2.0-beta"], {"pre": True}, "v0.2.0-beta"),
        (["v0.1.0", "v0.2.0", "latest", "v1", "v2.0"], {}, "v0.2.0"),
        (["v0.1.0", "v0.2.0"], {"to": "0.1.0"}, "v0.1.0"),
        (["v0.1.0", "v0.2.0-rc.1"], {"to": "v0.2.0-rc.1"}, "v0.2.0-rc.1"),
    ],
)
def test_select_release_tag(cli, tags, kwargs, expected) -> None:
    assert cli.select_release_tag(tags, **kwargs) == expected


@pytest.mark.parametrize(
    ("tags", "kwargs", "needle"),
    [
        ([], {}, "no release tags"),
        (["v0.2.0-rc.1"], {}, "without --pre"),
        (["v0.1.0"], {"to": "v0.3.0"}, "not found"),
        (["v0.1.0"], {"to": "main"}, "not a release version"),
    ],
)
def test_select_release_tag_errors(cli, tags, kwargs, needle) -> None:
    with pytest.raises(ValueError, match=needle):
        cli.select_release_tag(tags, **kwargs)


def test_semver_key_rejects_non_tags(cli) -> None:
    with pytest.raises(ValueError):
        cli.semver_key("main")


# --- the update flow ----------------------------------------------------------


def test_update_moves_to_latest_release_and_pulls(cli, repo, monkeypatch) -> None:
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0", "v0.2.0", "v0.3.0-rc.1"],
                   head_tag="v0.1.0")
    assert cli.main(["update"]) == 0

    fetch = shell.git_calls("fetch")[0]
    assert fetch[3:] == ["fetch", "--tags", "--force", "--prune", "--prune-tags"]
    checkout = shell.git_calls("checkout")[0]
    assert checkout[-1] == "v0.2.0"  # prerelease skipped, never main
    verbs = [next(a for a in c if a in ("pull", "build", "up")) for c, _ in shell.compose_calls()]
    assert verbs == ["pull", "up"]
    for cmd, kwargs in shell.compose_calls():
        assert kwargs["env"]["EPHEMERAL_VERSION"] == "0.2.0"
        assert str(repo / "docker-compose.dev.yml") not in cmd  # release mode
    assert _env_version(repo) == "0.2.0"
    # Order: dirty check before any network/checkout work.
    order = [
        next(a for a in c if a in ("status", "fetch", "checkout")) if c[0] == "git" else c[-1]
        for c, _ in shell.calls
        if c[0] != "git" or {"status", "fetch", "checkout"} & set(c)
    ]
    assert order.index("status") < order.index("fetch") < order.index("checkout")


def test_update_pre_and_to(cli, repo, monkeypatch) -> None:
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0", "v0.2.0-rc.1"], head_tag="v0.1.0")
    assert cli.main(["update", "--pre"]) == 0
    assert shell.git_calls("checkout")[0][-1] == "v0.2.0-rc.1"
    assert _env_version(repo) == "0.2.0-rc.1"


def test_update_to_older_release_warns_about_migrations(cli, repo, monkeypatch, capsys) -> None:
    _write_version(repo, "0.2.0")
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0", "v0.2.0"], head_tag="v0.2.0")
    assert cli.main(["update", "--to", "v0.1.0"]) == 0
    assert shell.git_calls("checkout")[0][-1] == "v0.1.0"
    assert "Downgrading" in capsys.readouterr().out


def test_update_refuses_dirty_tree(cli, repo, monkeypatch, capsys) -> None:
    shell = _shell(cli, monkeypatch, repo, tags=["v0.2.0"], dirty=" M backend/app/main.py")
    with pytest.raises(SystemExit) as exc:
        cli.main(["update"])
    assert exc.value.code == 1
    assert not shell.git_calls("fetch") and not shell.git_calls("checkout")
    assert not shell.compose_calls()
    assert "local changes" in capsys.readouterr().err
    status = shell.git_calls("status")[0]
    assert "--untracked-files=no" in status  # .env / overrides never count


def test_update_requires_git_checkout(cli, repo, monkeypatch, capsys) -> None:
    (repo / ".git").rmdir()
    shell = _shell(cli, monkeypatch, repo, tags=[])
    with pytest.raises(SystemExit):
        cli.main(["update"])
    assert shell.calls == []
    assert "git clone --branch v0.1.0" in capsys.readouterr().err


def test_update_fetch_failure_stops(cli, repo, monkeypatch) -> None:
    shell = _shell(cli, monkeypatch, repo, tags=["v0.2.0"])
    shell.fail.add("fetch")
    with pytest.raises(SystemExit):
        cli.main(["update"])
    assert not shell.git_calls("checkout") and not shell.compose_calls()


def test_update_unknown_target_fails(cli, repo, monkeypatch, capsys) -> None:
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0"])
    with pytest.raises(SystemExit):
        cli.main(["update", "--to", "v9.9.9"])
    assert not shell.git_calls("checkout")
    assert "not found" in capsys.readouterr().err


def test_update_checkout_newer_than_latest_is_a_noop(cli, repo, monkeypatch, capsys) -> None:
    _write_version(repo, "0.3.0-rc.1")
    shell = _shell(cli, monkeypatch, repo, tags=["v0.2.0", "v0.3.0-rc.1"], head_tag="v0.3.0-rc.1")
    assert cli.main(["update"]) == 0
    assert not shell.git_calls("checkout") and not shell.compose_calls()
    assert "nothing to do" in capsys.readouterr().out


def test_update_already_on_target_repulls(cli, repo, monkeypatch, capsys) -> None:
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0"], head_tag="v0.1.0")
    assert cli.main(["update"]) == 0
    assert not shell.git_calls("checkout")
    assert len(shell.compose_calls()) == 2
    assert "Already on v0.1.0" in capsys.readouterr().out


def test_update_pull_failure_restores_branch_and_env(cli, repo, monkeypatch, capsys) -> None:
    (repo / ".env").write_text("GITHUB_WEBHOOK_SECRET=s3cret\nEPHEMERAL_VERSION=0.1.0\n")
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0", "v0.2.0"], branch="main")
    shell.fail.add("pull")
    with pytest.raises(SystemExit):
        cli.main(["update"])
    checkouts = shell.git_calls("checkout")
    assert [c[-1] for c in checkouts] == ["v0.2.0", "main"]
    assert _env_version(repo) == "0.1.0"  # .env untouched
    verbs = [next(a for a in c if a in ("pull", "build", "up")) for c, _ in shell.compose_calls()]
    assert verbs == ["pull"]  # never `up` after a failed pull
    assert "restored the checkout to main" in capsys.readouterr().err


def test_update_pull_failure_detached_restores_commit(cli, repo, monkeypatch) -> None:
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0", "v0.2.0"], head_tag="v0.1.0")
    shell.fail.add("pull")
    with pytest.raises(SystemExit):
        cli.main(["update"])
    assert shell.git_calls("checkout")[-1][-1] == "0123456789abcdef0123"


def test_update_restore_failure_says_how_to_fix(cli, repo, monkeypatch, capsys) -> None:
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0", "v0.2.0"], branch="main")
    shell.fail.add("pull")
    original = shell.__call__

    def flaky(cmd, **kwargs):
        if list(cmd)[-1] == "main" and "checkout" in cmd:
            raise subprocess.CalledProcessError(1, cmd)
        return original(cmd, **kwargs)

    monkeypatch.setattr(cli.subprocess, "run", flaky)
    with pytest.raises(SystemExit):
        cli.main(["update"])
    assert "could NOT restore the checkout" in capsys.readouterr().err


def test_update_dev_mode_rebuilds_instead_of_pulling(cli, repo, monkeypatch, capsys) -> None:
    (repo / ".env").write_text("GITHUB_WEBHOOK_SECRET=s3cret\nEPHEMERAL_DEV=1\n")
    shell = _shell(cli, monkeypatch, repo, tags=["v0.1.0", "v0.2.0"], head_tag="v0.1.0")
    assert cli.main(["update"]) == 0
    calls = shell.compose_calls()
    verbs = [next(a for a in c if a in ("pull", "build", "up")) for c, _ in calls]
    assert verbs == ["build", "up"]
    assert all(str(repo / "docker-compose.dev.yml") in c for c, _ in calls)
    assert "Dev mode (EPHEMERAL_DEV=1)" in capsys.readouterr().out
    assert _env_version(repo) == "0.2.0"


def test_update_unhealthy_suggests_rollback(cli, repo, monkeypatch, capsys) -> None:
    _shell(cli, monkeypatch, repo, tags=["v0.1.0", "v0.2.0"], head_tag="v0.1.0")
    monkeypatch.setattr(cli, "wait_for_health", lambda _t: False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["update"])
    assert exc.value.code == 1
    assert "ephemeral update --to v0.1.0" in capsys.readouterr().err


def test_update_git_missing(cli, repo, monkeypatch) -> None:
    shell = FakeShell(repo, tags=["v0.2.0"])

    def no_git(cmd, **kwargs):
        if list(cmd)[0] == "git" and "fetch" in cmd:
            raise FileNotFoundError("git")
        return shell(cmd, **kwargs)

    monkeypatch.setattr(cli.subprocess, "run", no_git)
    with pytest.raises(SystemExit):
        cli.main(["update"])


def test_update_status_failure(cli, repo, monkeypatch) -> None:
    def broken(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", broken)
    with pytest.raises(SystemExit):
        cli.main(["update"])


def test_update_help_documents_flags(cli, capsys) -> None:
    with pytest.raises(SystemExit):
        cli.main(["update", "--help"])
    out = capsys.readouterr().out
    assert "--to" in out and "--pre" in out and "release tag" in out

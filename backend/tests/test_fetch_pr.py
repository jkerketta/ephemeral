"""B1 (R2 private repos, R3 forks, R4 superseded SHA): the PR head is
fetched from the BASE repo's ``refs/pull/<n>/head`` with env-only auth.

Real git against local bare repos served over ``file://``.
"""

from __future__ import annotations

import base64
import logging
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import Settings
from app.services import docker as docker_module
from app.services.docker import (
    PR_REF,
    DockerService,
    DockerServiceError,
    SupersededError,
    git_auth_env,
    scrub_secrets,
)

TOKEN = "ghs_s3cretInstallationToken"


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "init.defaultBranch=main", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(work: Path, name: str, content: str) -> str:
    (work / name).write_text(content)
    _git("add", name, cwd=work)
    _git("commit", "-q", "-m", name, cwd=work)
    return _git("rev-parse", "HEAD", cwd=work)


@pytest.fixture
def base(tmp_path: Path) -> Path:
    """``<base>/owner/repo.git``: main has one commit; refs/pull/1/head
    points at a commit that exists on NO branch of the base repo (the
    fork-PR shape: GitHub mirrors the fork head into the base repo)."""
    root = tmp_path / "remote"
    bare = root / "owner" / "repo.git"
    bare.parent.mkdir(parents=True)
    _git("init", "-q", "--bare", str(bare))
    work = tmp_path / "work"
    _git("init", "-q", str(work))
    _commit(work, "README", "main\n")
    _git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=work)
    _git("checkout", "-q", "-b", "fork-feature", cwd=work)
    head = _commit(work, "app.txt", "pr head\n")
    _git("push", "-q", str(bare), f"{head}:refs/pull/1/head", cwd=work)
    (root / "head").write_text(head)
    return root


@pytest.fixture
def settings(base: Path) -> Settings:
    return Settings(
        github_app_id="1",
        github_webhook_secret="s",
        github_git_base_url=f"file://{base}",
    )


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_module, "_SUBPROCESS_HOME", str(tmp_path / "home"))


def _head(base: Path) -> str:
    return (base / "head").read_text()


def test_fetches_pr_head_absent_from_base_branches(
    settings: Settings, base: Path, tmp_path: Path
) -> None:
    dest = tmp_path / "checkout"
    branches = _git("--git-dir", str(base / "owner" / "repo.git"), "branch", "--contains", _head(base))
    assert branches == ""  # fork-style: no base branch holds the PR head

    got = DockerService(settings=settings)._fetch_pr_head_sync(
        "owner", "repo", 1, _head(base), dest, token=TOKEN
    )

    assert got == dest
    assert (dest / "app.txt").read_text() == "pr head\n"
    assert _git("rev-parse", "HEAD", cwd=dest) == _head(base)
    assert _git("rev-parse", PR_REF, cwd=dest) == _head(base)
    # Shallow: only the PR head commit was transferred.
    assert _git("rev-list", "--count", "HEAD", cwd=dest) == "1"


def test_superseded_sha_raises_distinct_error(
    settings: Settings, base: Path, tmp_path: Path
) -> None:
    stale = "0" * 40
    with pytest.raises(SupersededError) as exc_info:
        DockerService(settings=settings)._fetch_pr_head_sync(
            "owner", "repo", 1, stale, tmp_path / "checkout"
        )
    assert not isinstance(exc_info.value, DockerServiceError)
    assert exc_info.value.actual == _head(base)
    assert exc_info.value.expected == stale


def test_uppercase_event_sha_still_matches(
    settings: Settings, base: Path, tmp_path: Path
) -> None:
    DockerService(settings=settings)._fetch_pr_head_sync(
        "owner", "repo", 1, _head(base).upper(), tmp_path / "c"
    )


def test_missing_pr_ref_fails_without_leaking_token(
    settings: Settings, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(DockerServiceError, match="refs/pull/9/head") as exc_info:
            DockerService(settings=settings)._fetch_pr_head_sync(
                "owner", "repo", 9, "a" * 40, tmp_path / "c", token=TOKEN
            )
    b64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    for text in (str(exc_info.value), caplog.text):
        assert TOKEN not in text and b64 not in text


def test_token_only_in_env_never_argv_or_git_config(
    settings: Settings, base: Path, tmp_path: Path
) -> None:
    dest = tmp_path / "checkout"
    real_run = subprocess.run
    calls: list[tuple[list[str], dict[str, str]]] = []

    def spy(cmd, *args, **kwargs):
        calls.append((list(cmd), dict(kwargs.get("env") or {})))
        return real_run(cmd, *args, **kwargs)

    with patch("app.services.docker.subprocess.run", side_effect=spy):
        DockerService(settings=settings)._fetch_pr_head_sync(
            "owner", "repo", 1, _head(base), dest, token=TOKEN
        )

    b64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert len(calls) == 4  # init, fetch, rev-parse, checkout
    for cmd, env in calls:
        assert not any(TOKEN in arg or b64 in arg for arg in cmd), cmd
    fetch_env = next(env for cmd, env in calls if "fetch" in cmd)
    # Private-repo auth: an http.extraHeader injected purely via env.
    assert fetch_env["GIT_CONFIG_COUNT"] == "1"
    assert fetch_env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert fetch_env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {b64}"
    assert fetch_env["GIT_TERMINAL_PROMPT"] == "0"
    # Only the fetch carries the credential.
    others = [env for cmd, env in calls if "fetch" not in cmd]
    assert all("GIT_CONFIG_VALUE_0" not in env for env in others)
    on_disk = "".join(
        p.read_text(errors="replace") for p in (dest / ".git").rglob("*")
        if p.is_file() and p.suffix not in (".pack", ".idx")
    )
    assert TOKEN not in on_disk and b64 not in on_disk


def test_no_token_means_no_auth_header(
    settings: Settings, base: Path, tmp_path: Path
) -> None:
    real_run = subprocess.run
    envs: list[dict[str, str]] = []

    def spy(cmd, *args, **kwargs):
        envs.append(dict(kwargs.get("env") or {}))
        return real_run(cmd, *args, **kwargs)

    with patch("app.services.docker.subprocess.run", side_effect=spy):
        DockerService(settings=settings)._fetch_pr_head_sync(
            "owner", "repo", 1, _head(base), tmp_path / "c"
        )
    assert all("GIT_CONFIG_COUNT" not in env for env in envs)


def test_fetch_uses_base_repo_url_and_timeout(tmp_path: Path) -> None:
    settings = Settings(github_app_id="1", github_webhook_secret="s")
    with patch(
        "app.services.docker.subprocess.run",
        side_effect=[
            subprocess.CompletedProcess([], 0, b"", b""),
            subprocess.TimeoutExpired(cmd=["git"], timeout=120),
        ],
    ) as run:
        with pytest.raises(DockerServiceError, match="timed out after 120s"):
            DockerService(settings=settings)._fetch_pr_head_sync(
                "Owner", "Repo", 5, "a" * 40, tmp_path / "c", token=TOKEN
            )
    fetch = run.call_args_list[1]
    assert "https://github.com/Owner/Repo.git" in fetch.args[0]
    assert "+refs/pull/5/head:refs/ephemeral/pr" in fetch.args[0]
    assert fetch.kwargs["timeout"] == 120


def test_scrub_secrets_masks_raw_and_b64_forms() -> None:
    b64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    text = f"a {TOKEN} b {b64} c https://u:p@h/x"
    assert scrub_secrets(text, TOKEN, None) == "a *** b *** c https://***@h/x"
    assert scrub_secrets(None, TOKEN) == ""
    assert git_auth_env(TOKEN)["GIT_CONFIG_VALUE_0"].endswith(b64)


async def test_async_wrapper_returns_checkout(
    settings: Settings, base: Path, tmp_path: Path
) -> None:
    dest = await DockerService(settings=settings).fetch_pr_head(
        "owner", "repo", 1, _head(base), tmp_path / "c", token=TOKEN
    )
    assert (dest / "app.txt").is_file()

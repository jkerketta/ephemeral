"""installer/install.sh: webhook-secret gate (functional run with stubs).

The documented flow is install, then ``ephemeral init`` (which creates the
GitHub App and writes GITHUB_WEBHOOK_SECRET), so a blank secret is allowed
at install time while no App is configured; ``ephemeral start`` keeps
refusing it. A hand-configured App without a secret still fails closed.

The script runs from a throwaway copy of the checkout with a stub
``docker`` on PATH and a stub ``setup-cli.sh`` (so nothing is linked onto
the real PATH).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is required")

DOCKER_STUB = """#!/usr/bin/env bash
case "$*" in
  info*) echo '{}' ;;
  "compose version"*) echo 'Docker Compose version v2.30.0' ;;
  version*) echo '27.0.0' ;;
esac
exit 0
"""

SETUP_CLI_STUB = """#!/usr/bin/env bash
touch "$(dirname "$0")/../cli-installed"
echo "stub: CLI installed"
"""


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "installer").mkdir(parents=True)
    (repo / "backend" / "app").mkdir(parents=True)
    for rel in ("installer/install.sh", "installer/ephemeral-cli.py", "docker-compose.yml", ".env.example"):
        shutil.copy(REPO_ROOT / rel, repo / rel)
    shutil.copy(REPO_ROOT / "backend/app/__init__.py", repo / "backend/app/__init__.py")
    (repo / "installer" / "setup-cli.sh").write_text(SETUP_CLI_STUB)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(DOCKER_STUB)
    (bin_dir / "docker").chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)
    return repo


def _install(checkout: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {
        "PATH": f"{checkout.parent / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(checkout.parent),
        "EPHEMERAL_SKIP_HOST_WARNING": "1",
        "NO_COLOR": "1",
    }
    return subprocess.run(
        [BASH, str(checkout / "installer" / "install.sh"), "--ci", "--skip-preflight"],
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )


def _env_value(checkout: Path, key: str) -> str | None:
    for line in (checkout / ".env").read_text().splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    return None


def test_blank_secret_without_an_app_installs_and_points_at_init(checkout: Path) -> None:
    result = _install(checkout)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert (checkout / "cli-installed").exists(), "the CLI must be installed"
    assert "run 'ephemeral init' next" in out
    assert "refuses to run until then" in out
    assert "required: it also writes" in result.stdout
    assert "ssh -L 8765:127.0.0.1:8765" in result.stdout
    assert not _env_value(checkout, "GITHUB_WEBHOOK_SECRET")


def test_blank_secret_with_a_hand_configured_app_is_refused(checkout: Path) -> None:
    result = _install(checkout, GITHUB_APP_ID="12345")
    assert result.returncode == 1
    assert "refusing to complete the install" in result.stderr
    assert not (checkout / "cli-installed").exists()


def test_configured_secret_installs_without_the_init_warning(checkout: Path) -> None:
    result = _install(checkout, GITHUB_APP_ID="12345", GITHUB_WEBHOOK_SECRET="s3cret-value")
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "run 'ephemeral init' next" not in out
    assert "s3cret-value" not in out  # never echoed
    assert _env_value(checkout, "GITHUB_WEBHOOK_SECRET") == "s3cret-value"
    assert "egress-guard" in result.stdout  # logs hint lists the guard service

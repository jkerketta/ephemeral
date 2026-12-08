"""W3.1 single version source and W3.4 canonical install command.

``app.__version__`` is the source; everything that cannot import it
(Dockerfile ARG default, compose image default, install.sh, the host CLI)
is pinned to it here, so a release bump that misses a copy fails CI.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import stat
import sys
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import __version__
from app.config import Settings
from app.main import create_app
from app.routers import health

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_INSTALL = (
    "git clone --branch v0.1.0 https://github.com/jkerketta/ephemeral"
    " && cd ephemeral && ./installer/install.sh"
)


def _load_cli() -> object:
    spec = importlib.util.spec_from_file_location(
        "ephemeral_cli_versioning", REPO_ROOT / "installer" / "ephemeral-cli.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _cli_version_output() -> str:
    cli = _load_cli()
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
        cli.main(["--version"])  # type: ignore[attr-defined]
    assert exc.value.code == 0
    return out.getvalue().strip()


def _health_version() -> str:
    app = FastAPI()
    app.include_router(health.router)
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    return response.json()["version"]


def _dockerfile_version() -> str:
    text = (REPO_ROOT / "backend" / "Dockerfile").read_text()
    match = re.search(r"^ARG EPHEMERAL_VERSION=(\S+)$", text, re.M)
    assert match, "Dockerfile must declare ARG EPHEMERAL_VERSION=<default>"
    assert 'org.opencontainers.image.version="${EPHEMERAL_VERSION}"' in text
    return match.group(1)


def test_version_is_semver() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?", __version__)


def test_health_cli_and_image_label_report_the_same_version() -> None:
    """The W3.1 acceptance test: /health, `ephemeral --version` and the
    image label default all equal app.__version__."""
    assert _health_version() == __version__
    assert _cli_version_output() == f"ephemeral {__version__}"
    assert _dockerfile_version() == __version__


def test_openapi_reports_version() -> None:
    app = create_app(Settings(database_url="sqlite+aiosqlite:///test.db"))
    assert app.version == __version__


def test_compose_image_defaults_to_this_version() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    service = compose["services"]["ephemeral"]
    assert service["image"] == (
        "${EPHEMERAL_IMAGE:-ghcr.io/jkerketta/ephemeral-backend}"
        f":${{EPHEMERAL_VERSION:-{__version__}}}"
    )
    assert "build" not in service  # a fresh install never builds (W3.3)


def test_env_example_has_no_version_override() -> None:
    text = (REPO_ROOT / ".env.example").read_text()
    assert "APP_VERSION" not in text
    # The image tag line is commented out: an uncommented default would go
    # stale on the next release.
    assert not re.search(r"^EPHEMERAL_VERSION=", text, re.M)


def test_cli_reads_version_relative_to_its_repo(tmp_path: Path) -> None:
    cli = _load_cli()
    init = tmp_path / "backend" / "app" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text('"""x."""\n# __version__ = "0.0.1" in a comment\n__version__ = "9.8.7"\n')
    assert cli.read_version(tmp_path) == "9.8.7"  # type: ignore[attr-defined]
    assert cli.read_version(tmp_path / "missing") is None  # type: ignore[attr-defined]
    init.write_text("nothing here\n")
    assert cli.read_version(tmp_path) is None  # type: ignore[attr-defined]


class TestCanonicalInstallCommand:
    def test_matches_current_version(self) -> None:
        assert f"--branch v{__version__} " in CANONICAL_INSTALL

    def test_cli_constant(self) -> None:
        cli = _load_cli()
        assert cli.install_command() == CANONICAL_INSTALL  # type: ignore[attr-defined]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert cli.main(["install-command"]) == 0  # type: ignore[attr-defined]
        assert out.getvalue().strip() == CANONICAL_INSTALL

    def test_install_sh_header_and_variable(self) -> None:
        text = (REPO_ROOT / "installer" / "install.sh").read_text()
        header = text.split("set -euo pipefail", 1)[0]
        assert f"#   {CANONICAL_INSTALL}\n" in header
        assert f'INSTALL_COMMAND="{CANONICAL_INSTALL}"' in text

    def test_install_sh_is_executable(self) -> None:
        """`./installer/install.sh` in the canonical command needs +x."""
        mode = (REPO_ROOT / "installer" / "install.sh").stat().st_mode
        assert mode & stat.S_IXUSR

    def test_installer_never_moves_the_checkout(self) -> None:
        """Re-running install.sh must not pull main over a release tag."""
        text = (REPO_ROOT / "installer" / "install.sh").read_text()
        code = "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        assert "git pull" not in code
        assert "git clone" not in code.replace(CANONICAL_INSTALL, "")

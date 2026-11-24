"""Backend image & stack wiring contract (retro-audit CRITICAL).

The documented deployment must actually be able to drive previews: the
backend container needs the Docker CLI + Compose v2 plugin installed in
its image, the daemon socket mounted, and ``git`` available for branch
PR fetches.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def dockerfile() -> str:
    return (REPO_ROOT / "backend" / "Dockerfile").read_text()


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())


class TestBackendImageTools:
    def test_installs_git(self, dockerfile: str) -> None:
        assert "git" in dockerfile

    def test_installs_docker_cli_static_binary(
        self, dockerfile: str
    ) -> None:
        """The docker CLI must exist in the image (the compose pipeline
        shells out to `docker`). Either the static release binary or a distro
        package satisfies this."""
        assert ("download.docker.com" in dockerfile) or (
            "docker-cli" in dockerfile or "docker.io" in dockerfile
        )

    def test_installs_compose_v2_plugin_into_cli_plugins_dir(
        self, dockerfile: str
    ) -> None:
        """`docker compose` is a CLI plugin: the binary must land in a
        cli-plugins search path (/usr/local/lib/docker/cli-plugins)."""
        assert "cli-plugins" in dockerfile
        assert "docker-compose" in dockerfile


class TestBackendImageDigestPinning:
    """MED-1: binaries are integrity-verified before install.

    The backend image holds a read-write docker.sock, so a MITM'd
    download of the CLI/compose binaries means host root. Both downloads
    must be sha256-verified at build time.
    """

    def test_cli_tgz_digests_are_pinned(self, dockerfile: str) -> None:
        """Both arch digests are hardcoded ARGs."""
        assert "DOCKER_CLI_TGZ_SHA256_X86_64=" in dockerfile
        assert "DOCKER_CLI_TGZ_SHA256_AARCH64=" in dockerfile
        for line in dockerfile.splitlines():
            if line.startswith("ARG DOCKER_CLI_TGZ_SHA256_"):
                digest = line.split("=", 1)[1].strip()
                assert len(digest) == 64, line
                int(digest, 16)

    def test_cli_tgz_is_digest_verified(self, dockerfile: str) -> None:
        """The tgz downloads are checked with `sha256sum -c` before
        extraction."""
        assert "sha256sum -c digests.txt" in dockerfile
        assert "docker-x86_64.tgz" in dockerfile
        assert "docker-aarch64.tgz" in dockerfile

    def test_compose_uses_official_sha256_asset(
        self, dockerfile: str
    ) -> None:
        assert ".sha256" in dockerfile
        assert 'sha256sum -c "docker-compose-linux-${ARCH_DIR}.sha256"' in (
            dockerfile
        )


class TestBuildxPlugin:
    """R15: `docker compose build` needs the buildx plugin for BuildKit
    features (RUN --mount, # syntax=); installed digest-verified."""

    def test_buildx_version_is_pinned(self, dockerfile: str) -> None:
        line = next(
            l for l in dockerfile.splitlines()
            if l.startswith("ARG DOCKER_BUILDX_VERSION=")
        )
        version = line.split("=", 1)[1].strip()
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), version

    def test_buildx_installed_as_cli_plugin(self, dockerfile: str) -> None:
        assert "/usr/local/lib/docker/cli-plugins/docker-buildx" in dockerfile
        assert "docker buildx version" in dockerfile

    def test_buildx_uses_go_arch_asset_names(self, dockerfile: str) -> None:
        assert 'buildx-v${DOCKER_BUILDX_VERSION}.linux-${BUILDX_ARCH}' in dockerfile
        assert "amd64|arm64)" in dockerfile

    def test_buildx_verified_against_release_checksums(
        self, dockerfile: str
    ) -> None:
        assert '"${BUILDX_URL}/checksums.txt"' in dockerfile
        assert "sha256sum -c buildx.sha256" in dockerfile
        # Fail closed: exactly one anchored checksum line must match.
        assert 'test "$(wc -l < buildx.sha256)" -eq 1' in dockerfile
        assert '[ *]${BUILDX_ASSET}\\$"' in dockerfile

    def test_buildx_install_fails_closed_on_unknown_arch(
        self, dockerfile: str
    ) -> None:
        block = dockerfile[dockerfile.index("RUN BUILDX_ARCH"):]
        assert "exit 1" in block.split("esac", 1)[0]


class TestStackWiring:
    def test_ephemeral_service_mounts_docker_socket(
        self, compose: dict
    ) -> None:
        volumes = compose["services"]["ephemeral"]["volumes"]
        socket_mounts = [
            v for v in volumes if str(v).startswith("/var/run/docker.sock")
        ]
        assert socket_mounts, (
            "backend cannot reach the Docker daemon without the socket "
            "mounted; every preview build would fail inside the container"
        )
        # Build/run/remove need writes; :ro sockets can't create containers.
        assert not any(str(m).endswith(":ro") for m in socket_mounts)

    def test_ephemeral_service_forwards_docker_host(
        self, compose: dict
    ) -> None:
        """Operators pointing DOCKER_HOST elsewhere (socket proxy,
        remote daemon) must have that honored inside the container."""
        env = compose["services"]["ephemeral"]["environment"]
        assert any(str(e).startswith("DOCKER_HOST=") for e in env)

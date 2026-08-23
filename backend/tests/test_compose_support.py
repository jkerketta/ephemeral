"""Unit tests for Docker Compose stack support."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.config import Settings
from app.services.docker import COMPOSE_FILE, DockerService, DockerServiceError


@pytest.fixture
def settings() -> Settings:
    """Create a Settings instance for testing."""
    return Settings(
        database_url="sqlite+aiosqlite:///test.db",
        github_app_id="12345",
        docker_host="unix:///var/run/docker.sock",
    )


class TestHasCompose:
    """Tests for has_compose detection."""

    def test_returns_true_when_compose_file_exists(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        (tmp_path / "docker-compose.yml").write_text("services: {}\n")
        service = DockerService(settings=settings)

        assert service.has_compose(tmp_path) is True

    def test_returns_false_when_compose_file_missing(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)

        assert service.has_compose(tmp_path) is False

    def test_compose_file_constant(self) -> None:
        assert COMPOSE_FILE == "docker-compose.yml"


class TestComposeUp:
    """Tests for compose_up."""

    def test_runs_up_and_returns_container_ids(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)

        def fake_run(cmd, **kwargs):
            if "up" in cmd:
                assert kwargs == {
                    "cwd": tmp_path,
                    "check": True,
                    "capture_output": True,
                    "timeout": 600,
                }
                return MagicMock(returncode=0, stdout=b"", stderr=b"")
            return MagicMock(returncode=0, stdout=b"abc123\ndef456\n", stderr=b"")

        with patch("app.services.docker.subprocess.run", side_effect=fake_run) as m:
            ids = service.compose_up("ephemeral-pr-7", tmp_path)

        assert ids == ["abc123", "def456"]
        assert m.call_count == 2
        up_cmd = m.call_args_list[0].args[0]
        ps_cmd = m.call_args_list[1].args[0]
        assert up_cmd == [
            "docker", "compose", "-p", "ephemeral-pr-7", "up", "-d", "--build",
        ]
        assert ps_cmd == ["docker", "compose", "-p", "ephemeral-pr-7", "ps", "-q"]
        assert m.call_args_list[0].kwargs["cwd"] == tmp_path
        assert m.call_args_list[0].kwargs["timeout"] == 600
        assert m.call_args_list[0].kwargs["check"] is True

    def test_raises_on_nonzero_exit(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)
        error = subprocess.CalledProcessError(
            returncode=1,
            cmd=["docker", "compose", "up"],
            stderr=b"build failed",
        )

        with patch("app.services.docker.subprocess.run", side_effect=error):
            with pytest.raises(DockerServiceError, match="compose up failed"):
                service.compose_up("ephemeral-pr-7", tmp_path)

    def test_raises_on_timeout(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)
        error = subprocess.TimeoutExpired(cmd=["docker", "compose", "up"], timeout=600)

        with patch("app.services.docker.subprocess.run", side_effect=error):
            with pytest.raises(DockerServiceError, match="timed out"):
                service.compose_up("ephemeral-pr-7", tmp_path)


class TestComposeDown:
    """Tests for compose_down."""

    def test_runs_down_with_volumes(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)

        with patch(
            "app.services.docker.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=b"", stderr=b""),
        ) as m:
            service.compose_down("ephemeral-pr-7")

        cmd = m.call_args.args[0]
        assert cmd == ["docker", "compose", "-p", "ephemeral-pr-7", "down", "-v"]

    def test_raises_on_failure(self, settings: Settings, tmp_path: Path) -> None:
        service = DockerService(settings=settings)
        error = subprocess.CalledProcessError(
            returncode=1, cmd=["docker", "compose", "down"], stderr=b"err"
        )

        with patch("app.services.docker.subprocess.run", side_effect=error):
            with pytest.raises(DockerServiceError, match="compose down failed"):
                service.compose_down("ephemeral-pr-7")

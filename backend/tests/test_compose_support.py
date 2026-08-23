"""Unit tests for Docker Compose stack support."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.config import Settings
from app.services.docker import (
    COMPOSE_FILE,
    DockerService,
    DockerServiceError,
    NETWORK_NAME,
    traefik_labels,
)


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


class TestTraefikLabels:
    """Tests for the shared per-PR Traefik label builder."""

    def test_labels_are_namespaced_per_pr(self) -> None:
        labels_10 = traefik_labels(10, "ephemeral.local", 3000)
        labels_20 = traefik_labels(20, "ephemeral.local", 3000)

        assert labels_10["traefik.http.routers.preview-10.rule"] == (
            "Host(`pr-10.ephemeral.local`)"
        )
        assert labels_20["traefik.http.routers.preview-20.rule"] == (
            "Host(`pr-20.ephemeral.local`)"
        )
        assert labels_10["traefik.http.routers.preview-10.entrypoints"] == "web"
        assert (
            labels_10["traefik.http.services.preview-10.loadbalancer.server.port"]
            == "3000"
        )
        assert labels_10["ephemeral.preview"] == "true"
        assert labels_10["ephemeral.pr"] == "10"


def _make_container(
    container_id: str,
    *,
    labels: dict | None = None,
    name: str = "stack-web-1",
    image_tags: list | None = None,
) -> MagicMock:
    """Build a mock docker Container as returned by client.containers.get."""
    container = MagicMock()
    container.id = container_id
    container.labels = labels or {}
    container.attrs = {
        "Name": f"/{name}",
        "Config": {
            "Image": image_tags[0] if image_tags else "stack-web:latest",
            "Env": ["NODE_ENV=production", "PORT=3000"],
            "Cmd": ["node", "server.js"],
        },
    }
    container.image.tags = image_tags or ["stack-web:latest"]
    return container


class TestAttachTraefik:
    """Tests for attach_traefik."""

    def test_recreates_web_container_with_traefik_labels(
        self, settings: Settings
    ) -> None:
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 3000

        db_container = _make_container("db-id", labels={"com.docker.compose.service": "db"})
        web_container = _make_container(
            "web-id",
            labels={
                "ephemeral.web": "true",
                "com.docker.compose.project": "ephemeral-pr-7",
            },
            name="ephemeral-pr-7-web-1",
            image_tags=["testapp-web:latest"],
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [db_container, web_container]
        new_container = MagicMock()
        new_container.id = "new-web-id"
        mock_client.containers.run.return_value = new_container

        service = DockerService(settings=settings)
        service._client = mock_client

        url = service.attach_traefik(["db-id", "web-id"], 7)

        assert url == "https://pr-7.ephemeral.local"
        web_container.stop.assert_called_once_with(timeout=10)
        web_container.remove.assert_called_once_with(force=True)

        run_kwargs = mock_client.containers.run.call_args.kwargs
        run_args = mock_client.containers.run.call_args.args
        assert run_args[0] == "testapp-web:latest"
        assert run_kwargs["name"] == "ephemeral-pr-7-web-1"
        assert run_kwargs["network"] == NETWORK_NAME
        assert run_kwargs["environment"] == ["NODE_ENV=production", "PORT=3000"]

        labels = run_kwargs["labels"]
        assert labels["ephemeral.web"] == "true"
        assert labels["traefik.http.routers.preview-7.rule"] == (
            "Host(`pr-7.ephemeral.local`)"
        )
        assert labels["traefik.http.routers.preview-7.entrypoints"] == "web"
        assert (
            labels["traefik.http.services.preview-7.loadbalancer.server.port"]
            == "3000"
        )
        assert labels["ephemeral.pr"] == "7"

    def test_raises_when_no_web_labeled_container(
        self, settings: Settings
    ) -> None:
        db_container = _make_container("db-id", labels={})
        api_container = _make_container("api-id", labels={"other": "label"})

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [db_container, api_container]

        service = DockerService(settings=settings)
        service._client = mock_client

        with pytest.raises(DockerServiceError, match="ephemeral.web=true"):
            service.attach_traefik(["db-id", "api-id"], 7)

        mock_client.containers.run.assert_not_called()
        db_container.stop.assert_not_called()

    def test_missing_container_ids_are_skipped(self, settings: Settings) -> None:
        from docker.errors import NotFound

        web_container = _make_container(
            "web-id",
            labels={"ephemeral.web": "true"},
            image_tags=["testapp-web:latest"],
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [
            NotFound("gone"),
            NotFound("gone"),
            web_container,
        ]
        mock_client.containers.run.return_value = MagicMock()

        service = DockerService(settings=settings)
        service._client = mock_client

        url = service.attach_traefik(["a", "b", "web-id"], 3)

        assert url == "https://pr-3.ephemeral.local"
        web_container.remove.assert_called_once_with(force=True)

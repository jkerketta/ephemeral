"""Unit tests for Docker Compose stack support."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.models import PreviewEnvironment
from app.services.docker import (
    COMPOSE_FILE,
    NETWORK_NAME,
    DockerService,
    DockerServiceError,
    traefik_labels,
)
from app.services.github import GitHubService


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

    def test_raises_when_ps_fails(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)
        up_ok = MagicMock(returncode=0, stdout=b"", stderr=b"")
        ps_error = subprocess.CalledProcessError(
            returncode=1, cmd=["docker", "compose", "ps"], stderr=b"no project"
        )

        with patch(
            "app.services.docker.subprocess.run",
            side_effect=[up_ok, ps_error],
        ):
            with pytest.raises(DockerServiceError, match="compose ps failed"):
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


CLONE_DIR = Path("/tmp/ephemeral-test-clone")


def _make_docker_mock(*, has_compose: bool) -> MagicMock:
    """Build a mock DockerService wired for create_preview tests."""
    mock_docker = MagicMock()
    mock_docker._db = None
    mock_docker.clone_repo = AsyncMock(return_value=CLONE_DIR)
    mock_docker.has_compose = MagicMock(return_value=has_compose)
    mock_docker.has_compose.__name__ = "has_compose"
    return mock_docker


class TestStackModelColumn:
    """Tests for the stack column on PreviewEnvironment."""

    def test_stack_column_defaults_false(self) -> None:
        col = PreviewEnvironment.__table__.columns["stack"]
        assert col.default.arg is False

    @pytest.mark.asyncio
    async def test_create_preview_record_persists_stack_flag(
        self, settings: Settings
    ) -> None:
        mock_db = MagicMock()
        mock_db.add = MagicMock()
        mock_db.flush = AsyncMock()

        service = DockerService(settings=settings, db_session=mock_db)

        record = await service.create_preview_record(
            pr_number=42,
            repo="owner/repo",
            branch="feature/test",
            commit_sha="abc123",
            container_id=None,
            image_tag=None,
            preview_url="https://pr-42.ephemeral.local",
            stack=True,
        )

        assert record.stack is True
        assert record.container_id is None


class TestCreatePreviewStackPath:
    """Tests for Compose-aware lifecycle wiring in create_preview."""

    @pytest.mark.asyncio
    async def test_create_preview_uses_compose_when_detected(
        self, settings: Settings
    ) -> None:
        service = GitHubService(settings)

        mock_docker = _make_docker_mock(has_compose=True)
        mock_docker.compose_up = MagicMock(return_value=["c1", "c2"])
        mock_docker.attach_traefik = MagicMock(
            return_value="https://pr-42.ephemeral.local"
        )
        mock_docker.build_image = AsyncMock()
        mock_docker.start_container = AsyncMock()

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            result = await service.create_preview(
                "owner", "repo", 42, "feature/x", "sha1",
                docker_service=mock_docker,
            )

        assert result["status"] == "created"
        assert result["preview_url"] == "https://pr-42.ephemeral.local"
        mock_docker.clone_repo.assert_called_once_with(
            "https://github.com/owner/repo.git", "feature/x", "sha1", ANY
        )
        mock_docker.has_compose.assert_called_once_with(CLONE_DIR)
        mock_docker.compose_up.assert_called_once_with("ephemeral-pr-42", CLONE_DIR)
        mock_docker.attach_traefik.assert_called_once_with(["c1", "c2"], 42)
        mock_docker.build_image.assert_not_called()
        mock_docker.start_container.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_preview_single_image_when_no_compose(
        self, settings: Settings
    ) -> None:
        service = GitHubService(settings)

        mock_docker = _make_docker_mock(has_compose=False)
        mock_docker.build_image = AsyncMock(return_value="ephemeral-preview:sha1")
        mock_docker._ensure_network = AsyncMock()
        mock_docker.start_container = AsyncMock(return_value="container-abc-123")
        mock_docker.compose_up = MagicMock()
        mock_docker.attach_traefik = MagicMock()

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            result = await service.create_preview(
                "owner", "repo", 42, "feature/x", "sha1",
                docker_service=mock_docker,
            )

        assert result["status"] == "created"
        assert result["container_id"] == "container-abc-123"
        mock_docker.build_image.assert_called_once_with(
            "https://github.com/owner/repo.git",
            "feature/x",
            "sha1",
            repo_path=CLONE_DIR,
        )
        mock_docker.start_container.assert_called_once()
        mock_docker.compose_up.assert_not_called()
        mock_docker.attach_traefik.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_calls_are_offloaded_to_executor(
        self, settings: Settings
    ) -> None:
        service = GitHubService(settings)

        real_loop = asyncio.get_running_loop()
        real_run_in_executor = real_loop.run_in_executor
        offloaded: list[str] = []

        def spying_run_in_executor(executor, fn, *args):  # type: ignore[no-untyped-def]
            offloaded.append(getattr(fn, "__name__", str(fn)))
            return real_run_in_executor(executor, fn, *args)

        fake_loop = SimpleNamespace(run_in_executor=spying_run_in_executor)

        mock_docker = _make_docker_mock(has_compose=True)
        mock_docker.compose_up = MagicMock(return_value=["c1"])
        mock_docker.compose_up.__name__ = "compose_up"
        mock_docker.attach_traefik = MagicMock(
            return_value="https://pr-42.ephemeral.local"
        )
        mock_docker.attach_traefik.__name__ = "attach_traefik"

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
            patch(
                "app.services.github.asyncio.get_running_loop",
                return_value=fake_loop,
            ),
        ):
            await service.create_preview(
                "owner", "repo", 42, "feature/x", "sha1",
                docker_service=mock_docker,
            )

        assert "has_compose" in offloaded
        assert "compose_up" in offloaded
        assert "attach_traefik" in offloaded


class TestTeardownStackBranch:
    """Tests for Compose teardown wiring in teardown_preview."""

    @pytest.mark.asyncio
    async def test_teardown_runs_compose_down_for_stacks(
        self, settings: Settings
    ) -> None:
        service = GitHubService(settings)

        mock_record = MagicMock()
        mock_record.stack = True
        mock_record.container_id = "old-container-id"

        mock_docker = MagicMock()
        mock_docker._db = MagicMock()
        mock_docker.get_preview_by_pr = AsyncMock(return_value=mock_record)
        mock_docker.stop_container = AsyncMock()
        mock_docker.delete_preview_record = AsyncMock()
        mock_docker.compose_down = MagicMock(return_value=None)

        real_loop = asyncio.get_running_loop()

        with patch(
            "app.services.github.asyncio.get_running_loop", return_value=real_loop
        ):
            result = await service.teardown_preview(
                "owner", "repo", 42, docker_service=mock_docker
            )

        assert result["status"] == "torn_down"
        mock_docker.compose_down.assert_called_once_with("ephemeral-pr-42")
        mock_docker.stop_container.assert_not_called()
        mock_docker.delete_preview_record.assert_called_once_with(42, "owner/repo")

    @pytest.mark.asyncio
    async def test_teardown_stops_container_for_single_image(
        self, settings: Settings
    ) -> None:
        service = GitHubService(settings)

        mock_record = MagicMock()
        mock_record.stack = False
        mock_record.container_id = "container-abc-123"

        mock_docker = MagicMock()
        mock_docker._db = MagicMock()
        mock_docker.get_preview_by_pr = AsyncMock(return_value=mock_record)
        mock_docker.stop_container = AsyncMock()
        mock_docker.delete_preview_record = AsyncMock()
        mock_docker.compose_down = MagicMock()

        real_loop = asyncio.get_running_loop()

        with patch(
            "app.services.github.asyncio.get_running_loop", return_value=real_loop
        ):
            result = await service.teardown_preview(
                "owner", "repo", 42, docker_service=mock_docker
            )

        assert result["status"] == "torn_down"
        mock_docker.stop_container.assert_called_once_with("container-abc-123")
        mock_docker.compose_down.assert_not_called()

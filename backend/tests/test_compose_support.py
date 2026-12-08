"""Unit tests for Docker Compose stack support."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.models import PreviewEnvironment
from app.services.docker import (
    COMPOSE_FILES,
    SUBPROCESS_ENV_KEYS,
    DockerService,
    DockerServiceError,
    find_compose_file,
    preview_hostname,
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


class TestFindComposeFile:
    """Tests for find_compose_file detection."""

    def test_returns_file_when_compose_file_exists(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        (tmp_path / "docker-compose.yml").write_text("services: {}\n")
        assert find_compose_file(tmp_path) == tmp_path / "docker-compose.yml"

    def test_detects_canonical_names_in_precedence_order(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        assert COMPOSE_FILES == (
            "compose.yaml",
            "compose.yml",
            "docker-compose.yml",
        )

        # All three present → compose.yaml wins
        for name in COMPOSE_FILES:
            (tmp_path / name).write_text("services: {}\n")
        assert find_compose_file(tmp_path) == tmp_path / "compose.yaml"

        # No compose.yaml → compose.yml wins over docker-compose.yml
        (tmp_path / "compose.yaml").unlink()
        assert find_compose_file(tmp_path) == tmp_path / "compose.yml"

        # Only docker-compose.yml left
        (tmp_path / "compose.yml").unlink()
        assert find_compose_file(tmp_path) == tmp_path / "docker-compose.yml"

    def test_find_compose_file_returns_none_when_missing(
        self, tmp_path: Path
    ) -> None:
        assert find_compose_file(tmp_path) is None


def _write_compose(tmp_path: Path, body: str) -> Path:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(body)
    return compose_file


class TestComposePrivilegeFilter:
    """CRITICAL-2: PR-supplied compose must not grant host privileges.

    The filter runs before `docker compose up`; violations reject the
    preview with a clear error. Repos on the server-side trusted
    allowlist (EPHEMERAL_COMPOSE_TRUSTED_REPOS) bypass the filter.
    """

    def _up(self, settings: Settings, tmp_path: Path, body: str) -> None:
        """Raw-YAML pass (the first of the two policy passes)."""
        service = DockerService(settings=settings)
        compose_file = _write_compose(tmp_path, body)
        service._enforce_compose_privilege_policy(compose_file, "attacker/repo")

    def test_clean_compose_is_allowed(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        self._up(
            settings,
            tmp_path,
            """
services:
  web:
    build: .
    labels: ["ephemeral.web=true"]
""",
        )

    def test_rejects_docker_socket_short_mount(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="docker.sock"):
            self._up(
                settings,
                tmp_path,
                """
services:
  helper:
    image: alpine
    volumes: ["/var/run/docker.sock:/var/run/docker.sock"]
""",
            )

    def test_rejects_docker_socket_long_mount(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="docker.sock"):
            self._up(
                settings,
                tmp_path,
                """
services:
  helper:
    image: alpine
    volumes:
      - type: bind
        source: /var/run/docker.sock
        target: /var/run/docker.sock
""",
            )

    def test_rejects_privileged(self, settings: Settings, tmp_path: Path) -> None:
        with pytest.raises(DockerServiceError, match="privileged"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    privileged: true
""",
            )

    def test_rejects_host_pid_mode(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="pid"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    pid: host
""",
            )

    def test_rejects_numeric_pid_mode(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="pid"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    pid: 42
""",
            )

    def test_allows_private_pid_mode(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        self._up(
            settings,
            tmp_path,
            """
services:
  web:
    image: alpine
    pid: private
""",
        )

    def test_rejects_host_network_mode(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="network_mode"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    network_mode: host
""",
            )

    def test_rejects_root_bind_short_form(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="host root|/"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    volumes: ["/:/host"]
""",
            )

    def test_rejects_root_bind_long_form(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="host root|/"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    volumes:
      - type: bind
        source: /
        target: /host
""",
            )

    def test_rejects_socket_mount_dot_segment(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="docker.sock"):
            self._up(
                settings,
                tmp_path,
                """
services:
  helper:
    image: alpine
    volumes: ["/var/run/./docker.sock:/tmp/d.sock"]
""",
            )

    def test_rejects_socket_mount_double_slash(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="docker.sock"):
            self._up(
                settings,
                tmp_path,
                """
services:
  helper:
    image: alpine
    volumes: ["/var/run//docker.sock:/tmp/d.sock"]
""",
            )

    def test_rejects_socket_mount_parent_traversal(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="docker.sock"):
            self._up(
                settings,
                tmp_path,
                """
services:
  helper:
    image: alpine
    volumes: ["/var/run/sub/../docker.sock:/tmp/d.sock"]
""",
            )

    def test_rejects_socket_mount_long_form_dot_segment(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="docker.sock"):
            self._up(
                settings,
                tmp_path,
                """
services:
  helper:
    image: alpine
    volumes:
      - type: bind
        source: /var/run/./docker.sock
        target: /tmp/d.sock
""",
            )

    def test_rejects_root_bind_dot_slash(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="host root"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    volumes: ["/./:/hostroot"]
""",
            )

    def test_rejects_root_bind_traversal_escape(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="host root"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    volumes: ["/tmp/..:/escape"]
""",
            )

    def test_trusted_repo_bypasses_filter(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        settings.compose_trusted_repos = "owner/trusted"
        service = DockerService(settings=settings)
        compose_file = _write_compose(
            tmp_path,
            """
services:
  helper:
    image: alpine
    volumes: ["/var/run/docker.sock:/var/run/docker.sock"]
""",
        )
        service._enforce_compose_privilege_policy(compose_file, "owner/trusted", False)

    def test_unknown_repo_is_never_trusted(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """Fail closed: no repo identity means the filter applies."""
        settings.compose_trusted_repos = "owner/trusted"
        service = DockerService(settings=settings)
        compose_file = _write_compose(
            tmp_path,
            """
services:
  helper:
    image: alpine
    volumes: ["/var/run/docker.sock:/var/run/docker.sock"]
""",
        )
        with pytest.raises(DockerServiceError):
            service._enforce_compose_privilege_policy(compose_file, None)

    def test_invalid_yaml_is_rejected(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)
        compose_file = _write_compose(tmp_path, "services: [unclosed")
        with pytest.raises(DockerServiceError, match="parse"):
            service._enforce_compose_privilege_policy(compose_file, "a/b")

    def test_named_volumes_and_non_bind_long_form_are_ignored(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """Named volumes never touch the host; long-form volume-type
        entries with sock-looking names are not host binds."""
        self._up(
            settings,
            tmp_path,
            """
services:
  web:
    image: alpine
    volumes:
      - pgdata:/var/lib/postgresql/data
      - type: volume
        source: /var/run/docker.sock
        target: /socks
""",
        )

    def test_rejects_socket_mounted_via_destination_only(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """A bind whose target is the socket path grants daemon access
        even when the source is an odd path."""
        with pytest.raises(DockerServiceError, match="docker.sock"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    image: alpine
    volumes: ["/weird/place/docker.sock:/var/run/docker.sock"]
""",
            )

    # --- HIGH-2 regression probes (adversarial review 2026-09-16) -------

    def test_rejects_raw_device_in_sidecar(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="devices"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    build: .
    labels: ["ephemeral.web=true"]
  sidecar:
    image: alpine
    devices: ["/dev/sda:/dev/sda"]
""",
            )

    def test_rejects_cap_add_sys_admin(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="cap_add"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    build: .
    labels: ["ephemeral.web=true"]
  sidecar:
    image: alpine
    cap_add: [SYS_ADMIN]
""",
            )

    def test_rejects_cgroup_host(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="cgroup"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    build: .
    labels: ["ephemeral.web=true"]
  sidecar:
    image: alpine
    cgroup: host
""",
            )

    def test_rejects_userns_mode_host(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="userns_mode"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    build: .
    labels: ["ephemeral.web=true"]
  sidecar:
    image: alpine
    userns_mode: host
""",
            )

    def test_rejects_non_web_root_ssh_bind(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="host path|/root/.ssh"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    build: .
    labels: ["ephemeral.web=true"]
  sidecar:
    image: alpine
    volumes: ["/root/.ssh:/steal:ro"]
""",
            )

    def test_rejects_non_web_etc_shadow_bind(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="host path|/etc/shadow"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    build: .
    labels: ["ephemeral.web=true"]
  sidecar:
    image: alpine
    volumes: ["/etc/shadow:/shadow:ro"]
""",
            )

    def test_still_rejects_control_socket_in_sidecar(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        with pytest.raises(DockerServiceError, match="docker.sock"):
            self._up(
                settings,
                tmp_path,
                """
services:
  web:
    build: .
    labels: ["ephemeral.web=true"]
  db:
    image: alpine
    volumes: ["/var/run/docker.sock:/s"]
""",
            )


class TestComposeDown:
    """Tests for compose_down."""

    def test_runs_down_with_volumes(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)
        service._client = MagicMock()  # Traefik detach (C2) never hits a daemon

        with patch(
            "app.services.docker.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=b"", stderr=b""),
        ) as m:
            service.compose_down("ephemeral-pr-7")

        cmd = m.call_args.args[0]
        assert cmd == [
            "docker", "compose", "-p", "ephemeral-pr-7",
            "down", "-v", "--rmi", "local", "--remove-orphans",
        ]
        assert set(m.call_args.kwargs["env"]) == SUBPROCESS_ENV_KEYS

    def test_down_passes_compose_file_when_given(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)
        service._client = MagicMock()  # Traefik detach (C2) never hits a daemon
        compose_file = tmp_path / "compose.yml"

        with patch(
            "app.services.docker.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=b"", stderr=b""),
        ) as m:
            service.compose_down("proj", compose_file)

        cmd = m.call_args.args[0]
        assert cmd == [
            "docker", "compose", "-p", "proj", "-f", str(compose_file),
            "down", "-v", "--rmi", "local", "--remove-orphans",
        ]

    def test_raises_on_failure(self, settings: Settings, tmp_path: Path) -> None:
        service = DockerService(settings=settings)
        service._client = MagicMock()  # Traefik detach (C2) never hits a daemon
        error = subprocess.CalledProcessError(
            returncode=1, cmd=["docker", "compose", "down"], stderr=b"err"
        )

        with patch("app.services.docker.subprocess.run", side_effect=error):
            with pytest.raises(DockerServiceError, match="compose down failed"):
                service.compose_down("ephemeral-pr-7")


class TestPreviewHostname:
    def test_preview_hostname_includes_scope_when_given(self) -> None:
        assert preview_hostname(7, "ephemeral.local") == "pr-7.ephemeral.local"
        assert (
            preview_hostname(7, "ephemeral.local", "myrepo")
            == "pr-7-myrepo.ephemeral.local"
        )


STACK_PROJECT = "ephemeral-pr-42-owner-repo-b0a937"
LEGACY_STACK_PROJECT = "ephemeral-pr-42-ownerrepo"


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
        # Repo-scoped project name, matching create_preview, plus the
        # pre-2026-11-23 name so stacks created before the rename go too.
        assert [c.args for c in mock_docker.compose_down.call_args_list] == [
            (STACK_PROJECT,),
            (LEGACY_STACK_PROJECT,),
        ]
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

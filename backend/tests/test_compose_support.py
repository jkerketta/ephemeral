"""Unit tests for Docker Compose stack support."""

from __future__ import annotations

import asyncio
import subprocess
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.models import PreviewEnvironment
from app.services.docker import (
    COMPOSE_FILES,
    NETWORK_NAME,
    SUBPROCESS_ENV_KEYS,
    DockerService,
    DockerServiceError,
    find_compose_file,
    preview_hostname,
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
    """Tests for has_compose / find_compose_file detection."""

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


class TestComposeUp:
    """Tests for compose_up."""

    def test_runs_up_and_returns_container_ids(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)

        def fake_run(cmd, **kwargs):
            if "up" in cmd:
                env = kwargs.pop("env")
                assert set(env) == SUBPROCESS_ENV_KEYS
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

    def test_passes_compose_file_explicitly(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)
        compose_file = tmp_path / "compose.yaml"
        compose_file.write_text("services: {}\n")

        with patch(
            "app.services.docker.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=b"abc\n", stderr=b""),
        ) as m:
            service.compose_up("proj", tmp_path, compose_file)

        up_cmd = m.call_args_list[0].args[0]
        ps_cmd = m.call_args_list[1].args[0]
        assert up_cmd[:6] == [
            "docker", "compose", "-p", "proj", "-f", str(compose_file),
        ]
        assert up_cmd[6:] == ["up", "-d", "--build"]
        assert ps_cmd == [
            "docker", "compose", "-p", "proj", "-f", str(compose_file), "ps", "-q",
        ]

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
        service = DockerService(settings=settings)
        compose_file = _write_compose(tmp_path, body)
        with patch(
            "app.services.docker.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=b"c1\n", stderr=b""),
        ) as m:
            service.compose_up(
                "proj",
                tmp_path,
                compose_file,
                repo_full_name="attacker/repo",
            )
            assert m.call_count == 2  # filter passed → up + ps ran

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
        with patch(
            "app.services.docker.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=b"c1\n", stderr=b""),
        ):
            service.compose_up(
                "proj",
                tmp_path,
                compose_file,
                repo_full_name="owner/trusted",
            )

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
            service.compose_up("proj", tmp_path, compose_file)

    def test_invalid_yaml_is_rejected(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        service = DockerService(settings=settings)
        compose_file = _write_compose(tmp_path, "services: [unclosed")
        with pytest.raises(DockerServiceError, match="parse"):
            service.compose_up(
                "proj",
                tmp_path,
                compose_file,
                repo_full_name="a/b",
            )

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
        error = subprocess.CalledProcessError(
            returncode=1, cmd=["docker", "compose", "down"], stderr=b"err"
        )

        with patch("app.services.docker.subprocess.run", side_effect=error):
            with pytest.raises(DockerServiceError, match="compose down failed"):
                service.compose_down("ephemeral-pr-7")


class TestTraefikLabels:
    """Tests for the shared per-preview Traefik label builder."""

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

    def test_labels_are_scoped_per_repo_and_pr(self) -> None:
        """Same PR number on different repos must never collide."""
        repo_a = traefik_labels(7, "ephemeral.local", 3000, "repo-a")
        repo_b = traefik_labels(7, "ephemeral.local", 3000, "repo-b")

        assert repo_a["traefik.http.routers.preview-repo-a-7.rule"] == (
            "Host(`pr-7-repo-a.ephemeral.local`)"
        )
        assert repo_b["traefik.http.routers.preview-repo-b-7.rule"] == (
            "Host(`pr-7-repo-b.ephemeral.local`)"
        )
        assert set(repo_a.keys()) != set(repo_b.keys())
        assert repo_a["ephemeral.pr"] == "7"

    def test_preview_hostname_includes_scope_when_given(self) -> None:
        assert preview_hostname(7, "ephemeral.local") == "pr-7.ephemeral.local"
        assert (
            preview_hostname(7, "ephemeral.local", "myrepo")
            == "pr-7-myrepo.ephemeral.local"
        )


def _make_container(
    container_id: str,
    *,
    labels: dict | None = None,
    name: str = "stack-web-1",
    image_tags: list | None = None,
    networks: dict | None = None,
    exposed_ports: dict | None = None,
    cmd: list | None = None,
    entrypoint: list | None = None,
    working_dir: str | None = None,
    user: str | None = None,
    mounts: list | None = None,
) -> MagicMock:
    """Build a mock docker Container as returned by client.containers.get."""
    config: dict = {
        "Image": image_tags[0] if image_tags else "stack-web:latest",
        "Env": ["NODE_ENV=production", "PORT=3000"],
        "Cmd": ["node", "server.js"],
    }
    if exposed_ports is not None:
        config["ExposedPorts"] = exposed_ports
    if entrypoint is not None:
        config["Entrypoint"] = entrypoint
    if cmd is not None:
        config["Cmd"] = cmd
    if working_dir is not None:
        config["WorkingDir"] = working_dir
    if user is not None:
        config["User"] = user

    container = MagicMock()
    container.id = container_id
    container.labels = labels or {}
    container.attrs = {
        "Name": f"/{name}",
        "Config": config,
        "NetworkSettings": {
            "Networks": (
                networks
                if networks is not None
                else {f"proj_default": {"Aliases": [name]}}
            )
        },
        "Mounts": mounts or [],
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
            networks={"ephemeral-pr-7_default": {"Aliases": ["web"]}},
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [db_container, web_container]
        new_container = MagicMock()
        new_container.id = "new-web-id"
        mock_client.containers.run.return_value = new_container
        project_network = MagicMock()
        mock_client.networks.get.return_value = project_network

        service = DockerService(settings=settings)
        service._client = mock_client

        url = service.attach_traefik(["db-id", "web-id"], 7, "ownerrepo")

        assert url == "https://pr-7-ownerrepo.ephemeral.local"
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
        assert labels["traefik.http.routers.preview-ownerrepo-7.rule"] == (
            "Host(`pr-7-ownerrepo.ephemeral.local`)"
        )
        assert (
            labels["traefik.http.routers.preview-ownerrepo-7.entrypoints"] == "web"
        )
        assert (
            labels[
                "traefik.http.services.preview-ownerrepo-7.loadbalancer.server.port"
            ]
            == "3000"
        )
        assert labels["ephemeral.pr"] == "7"

    def test_recreated_container_joins_original_networks(
        self, settings: Settings
    ) -> None:
        """Regression: the recreated web container must rejoin the compose
        network(s), otherwise service DNS like host 'db' NXDOMAINs."""
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 3000

        original_networks = {
            "ephemeral-pr-7_default": {"Aliases": ["web"]},
            NETWORK_NAME: {},
        }
        web_container = _make_container(
            "web-id",
            labels={"ephemeral.web": "true"},
            name="proj-web-1",
            networks=original_networks,
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web_container]
        new_container = MagicMock()
        new_container.id = "new-web-id"
        mock_client.containers.run.return_value = new_container
        project_net = MagicMock()
        mock_client.networks.get.side_effect = lambda name: {
            "ephemeral-pr-7_default": project_net,
        }[name]

        service = DockerService(settings=settings)
        service._client = mock_client

        service.attach_traefik(["web-id"], 7)

        # The compose default network is reconnected with the original
        # aliases (service DNS like "web" must keep resolving) plus the
        # container-name alias; NETWORK_NAME needs no reconnect
        # (containers.run attached it).
        mock_client.networks.get.assert_called_once_with("ephemeral-pr-7_default")
        project_net.connect.assert_called_once_with(
            new_container, aliases=["web", "proj-web-1"]
        )

    def test_recreated_container_never_joins_control_network(
        self, settings: Settings
    ) -> None:
        """HIGH-1 isolation: even if a PR's compose attached its web
        service to the orchestrator's control network, the recreated
        container must not rejoin it — previews reach Traefik via the
        proxy network and nothing else crosses the trust boundary."""
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 3000

        original_networks = {
            "ephemeral-pr-7_default": {"Aliases": ["web"]},
            "ephemeral-control": {"Aliases": []},
        }
        web_container = _make_container(
            "web-id",
            labels={"ephemeral.web": "true"},
            name="proj-web-1",
            networks=original_networks,
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web_container]
        mock_client.containers.run.return_value = MagicMock()
        project_net = MagicMock()
        control_net = MagicMock()
        mock_client.networks.get.side_effect = lambda name: {
            "ephemeral-pr-7_default": project_net,
            "ephemeral-control": control_net,
        }[name]

        service = DockerService(settings=settings)
        service._client = mock_client

        service.attach_traefik(["web-id"], 7)

        reconnected = [
            call.args[0] for call in mock_client.networks.get.call_args_list
        ]
        assert "ephemeral-control" not in reconnected
        control_net.connect.assert_not_called()

    def test_preserves_cmd_entrypoint_workdir_user_and_volumes(
        self, settings: Settings
    ) -> None:
        """Named volumes survive the recreate; bind mounts never do — a
        PR-declared bind can point anywhere on the host filesystem, so
        they are stripped unconditionally (CRITICAL-2)."""
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 3000

        web_container = _make_container(
            "web-id",
            labels={"ephemeral.web": "true"},
            cmd=["node", "custom.js"],
            entrypoint=["docker-entrypoint.sh"],
            working_dir="/srv/app",
            user="1000:1000",
            mounts=[
                {
                    "Type": "volume",
                    "Name": "proj_data",
                    "Destination": "/data",
                    "Mode": "",
                    "RW": True,
                },
                {
                    "Type": "bind",
                    "Source": "/host/logs",
                    "Destination": "/logs",
                    "Mode": "",
                    "RW": False,
                },
                {"Type": "tmpfs", "Destination": "/cache"},  # skipped
            ],
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web_container]
        mock_client.containers.run.return_value = MagicMock()

        service = DockerService(settings=settings)
        service._client = mock_client

        service.attach_traefik(["web-id"], 7)

        run_kwargs = mock_client.containers.run.call_args.kwargs
        assert run_kwargs["command"] == ["node", "custom.js"]
        assert run_kwargs["entrypoint"] == ["docker-entrypoint.sh"]
        assert run_kwargs["working_dir"] == "/srv/app"
        assert run_kwargs["volumes"] == {
            "proj_data": {"bind": "/data", "mode": "rw"},
        }

    def test_detects_port_from_exposed_ports(self, settings: Settings) -> None:
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 9999  # must be overridden by ExposedPorts

        web_container = _make_container(
            "web-id",
            labels={"ephemeral.web": "true"},
            exposed_ports={"8080/tcp": {}, "9090/udp": {}},
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web_container]
        mock_client.containers.run.return_value = MagicMock()

        service = DockerService(settings=settings)
        service._client = mock_client

        url = service.attach_traefik(["web-id"], 7, "repo")

        assert url == "https://pr-7-repo.ephemeral.local"
        labels = mock_client.containers.run.call_args.kwargs["labels"]
        assert (
            labels["traefik.http.services.preview-repo-7.loadbalancer.server.port"]
            == "8080"
        )

    def test_falls_back_to_default_port_without_exposed_ports(
        self, settings: Settings
    ) -> None:
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 4321

        web_container = _make_container(
            "web-id", labels={"ephemeral.web": "true"}
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web_container]
        mock_client.containers.run.return_value = MagicMock()

        service = DockerService(settings=settings)
        service._client = mock_client

        service.attach_traefik(["web-id"], 7)

        labels = mock_client.containers.run.call_args.kwargs["labels"]
        assert (
            labels["traefik.http.services.preview-7.loadbalancer.server.port"]
            == "4321"
        )

    def test_harden_label_false_skips_read_only_hardening(
        self, settings: Settings
    ) -> None:
        """DEPRECATED path kept for the allowlisted case: see
        TestServerSideHardenAllowlist for the enforced policy."""
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 3000
        settings.harden_optout_repos = "owner/repo"

        relaxed = _make_container(
            "relaxed-id",
            labels={"ephemeral.web": "true", "ephemeral.harden": "false"},
            user="node",
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [relaxed]
        mock_client.containers.run.return_value = MagicMock()
        service = DockerService(settings=settings)
        service._client = mock_client
        service.attach_traefik(
            ["x"], 7, repo_full_name="owner/repo"
        )

        kwargs = mock_client.containers.run.call_args.kwargs
        assert "read_only" not in kwargs
        assert "pids_limit" not in kwargs
        assert "tmpfs" not in kwargs
        assert kwargs["user"] == "node"  # original User preserved

    def test_recreated_web_carries_repo_label(self, settings: Settings) -> None:
        """Label-based teardown needs ephemeral.repo on stack web containers."""
        web = _make_container("web-id", labels={"ephemeral.web": "true"})
        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web]
        mock_client.containers.run.return_value = MagicMock()
        service = DockerService(settings=settings)
        service._client = mock_client
        service.attach_traefik(["x"], 7, "scope", repo_full_name="Owner/Repo")

        labels = mock_client.containers.run.call_args.kwargs["labels"]
        assert labels["ephemeral.repo"] == "owner/repo"
        assert labels["ephemeral.managed"] == "true"

    def test_hardened_default_when_no_label(self, settings: Settings) -> None:
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 3000

        hardened = _make_container(
            "hardened-id", labels={"ephemeral.web": "true"}
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [hardened]
        mock_client.containers.run.return_value = MagicMock()
        service = DockerService(settings=settings)
        service._client = mock_client
        service.attach_traefik(["x"], 7)

        kwargs = mock_client.containers.run.call_args.kwargs
        assert kwargs["read_only"] is True
        assert kwargs["user"] == "1000:1000"
        assert kwargs["pids_limit"] == 100
        assert kwargs["tmpfs"] == {"/tmp": "size=64m"}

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

    def test_raises_when_multiple_web_labeled_containers(
        self, settings: Settings
    ) -> None:
        """Two ephemeral.web=true services must fail loudly, not last-wins."""
        web_one = _make_container(
            "web-one-id", labels={"ephemeral.web": "true"}, name="web-a"
        )
        web_two = _make_container(
            "web-two-id", labels={"ephemeral.web": "true"}, name="web-b"
        )

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web_one, web_two]

        service = DockerService(settings=settings)
        service._client = mock_client

        with pytest.raises(DockerServiceError, match="Multiple containers"):
            service.attach_traefik(["web-one-id", "web-two-id"], 7)

        mock_client.containers.run.assert_not_called()
        web_one.stop.assert_not_called()
        web_two.stop.assert_not_called()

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


class TestServerSideHardenAllowlist:
    """CRITICAL-2: `ephemeral.harden=false` is honored ONLY for repos on
    the server-side EPHEMERAL_HARDEN_OPTOUT_REPOS allowlist — the label
    alone (settable by any PR author) no longer relaxes hardening."""

    def _attach(
        self,
        settings: Settings,
        *,
        labels: dict,
        repo_full_name: str | None,
    ) -> dict:
        settings.traefik_domain = "ephemeral.local"
        settings.default_port = 3000
        web = _make_container("web-id", labels=labels, user="node")
        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web]
        mock_client.containers.run.return_value = MagicMock()
        service = DockerService(settings=settings)
        service._client = mock_client
        kwargs = (
            {"repo_full_name": repo_full_name} if repo_full_name else {}
        )
        service.attach_traefik(["web-id"], 7, **kwargs)
        return mock_client.containers.run.call_args.kwargs

    def test_label_ignored_for_non_allowlisted_repo(
        self, settings: Settings
    ) -> None:
        kwargs = self._attach(
            settings,
            labels={"ephemeral.web": "true", "ephemeral.harden": "false"},
            repo_full_name="attacker/repo",
        )
        assert kwargs["read_only"] is True
        assert kwargs["pids_limit"] == 100
        assert kwargs["tmpfs"] == {"/tmp": "size=64m"}

    def test_label_honored_for_allowlisted_repo(
        self, settings: Settings
    ) -> None:
        settings.harden_optout_repos = "owner/trusted, other/repo"
        kwargs = self._attach(
            settings,
            labels={"ephemeral.web": "true", "ephemeral.harden": "false"},
            repo_full_name="owner/trusted",
        )
        assert "read_only" not in kwargs
        assert "pids_limit" not in kwargs
        assert kwargs["user"] == "node"

    def test_missing_repo_identity_fails_closed(
        self, settings: Settings
    ) -> None:
        settings.harden_optout_repos = "*"
        kwargs = self._attach(
            settings,
            labels={"ephemeral.web": "true", "ephemeral.harden": "false"},
            repo_full_name=None,
        )
        assert kwargs["read_only"] is True

    def test_cap_drop_and_no_new_privileges_survive_optout(
        self, settings: Settings
    ) -> None:
        """Even allowlisted opt-outs keep the security baseline."""
        settings.harden_optout_repos = "owner/trusted"
        kwargs = self._attach(
            settings,
            labels={"ephemeral.web": "true", "ephemeral.harden": "false"},
            repo_full_name="owner/trusted",
        )
        assert kwargs["cap_drop"] == ["ALL"]
        assert kwargs["security_opt"] == ["no-new-privileges:true"]

    def test_bind_mounts_stripped_even_when_allowlisted(
        self, settings: Settings
    ) -> None:
        settings.traefik_domain = "ephemeral.local"
        web = _make_container(
            "web-id",
            labels={
                "ephemeral.web": "true",
                "ephemeral.harden": "false",
            },
            user="node",
            mounts=[
                {
                    "Type": "bind",
                    "Source": "/:/host",
                    "Destination": "/host",
                    "Mode": "",
                    "RW": True,
                },
                {
                    "Type": "volume",
                    "Name": "keepme",
                    "Destination": "/data",
                    "Mode": "",
                    "RW": True,
                },
            ],
        )
        mock_client = MagicMock()
        mock_client.containers.get.side_effect = [web]
        mock_client.containers.run.return_value = MagicMock()
        service = DockerService(settings=settings)
        service._client = mock_client
        service.attach_traefik(
            ["web-id"], 7, repo_full_name="owner/trusted"
        )
        volumes = mock_client.containers.run.call_args.kwargs["volumes"]
        assert volumes == {"keepme": {"bind": "/data", "mode": "rw"}}


CLONE_DIR = Path("/tmp/ephemeral-test-clone")
COMPOSE_FILE_PATH = CLONE_DIR / "compose.yaml"
STACK_PROJECT = "ephemeral-pr-42-owner-repo-b0a937"
LEGACY_STACK_PROJECT = "ephemeral-pr-42-ownerrepo"


def _make_docker_mock(*, compose_file: Path | None) -> MagicMock:
    """Build a mock DockerService wired for create_preview tests."""
    mock_docker = MagicMock()
    mock_docker._db = None
    mock_docker.clone_repo = AsyncMock(return_value=CLONE_DIR)
    mock_docker._ensure_network = AsyncMock()
    mock_docker.get_compose_file = MagicMock(return_value=compose_file)
    mock_docker.get_compose_file.__name__ = "get_compose_file"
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

        mock_docker = _make_docker_mock(compose_file=COMPOSE_FILE_PATH)
        mock_docker.compose_up = MagicMock(return_value=["c1", "c2"])
        mock_docker.attach_traefik = MagicMock(
            return_value="https://pr-42-ownerrepo.ephemeral.local"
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
        assert result["preview_url"] == "https://pr-42-ownerrepo.ephemeral.local"
        mock_docker.clone_repo.assert_called_once_with(
            "https://github.com/owner/repo.git", "feature/x", "sha1", ANY
        )
        mock_docker.get_compose_file.assert_called_once_with(CLONE_DIR)
        # Repo-scoped compose project (PR numbers collide across repos);
        # the owning repo rides along for the privilege filter and the
        # harden opt-out allowlist.
        mock_docker.compose_up.assert_called_once_with(
            STACK_PROJECT,
            CLONE_DIR,
            COMPOSE_FILE_PATH,
            repo_full_name="owner/repo",
        )
        mock_docker._ensure_network.assert_awaited_once()
        mock_docker.attach_traefik.assert_called_once_with(
            ["c1", "c2"], 42, "owner-repo-b0a937", repo_full_name="owner/repo"
        )
        mock_docker.build_image.assert_not_called()
        mock_docker.start_container.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_preview_failure_cleans_up_stack(
        self, settings: Settings
    ) -> None:
        """If attach_traefik raises after bring-up, the stack must be torn
        down best-effort — no DB record exists yet to trigger teardown later."""
        from app.services.docker import DockerServiceError

        service = GitHubService(settings)

        mock_docker = _make_docker_mock(compose_file=COMPOSE_FILE_PATH)
        mock_docker.compose_up = MagicMock(return_value=["c1", "c2"])
        mock_docker.attach_traefik = MagicMock(
            side_effect=DockerServiceError("boom")
        )
        mock_docker.compose_down = MagicMock()

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            result = await service.create_preview(
                "owner", "repo", 42, "feature/x", "sha1",
                docker_service=mock_docker,
            )

        assert result["status"] == "failed"
        mock_docker.compose_down.assert_called_once_with(STACK_PROJECT)

    @pytest.mark.asyncio
    async def test_create_preview_db_failure_cleans_up_stack(
        self, settings: Settings
    ) -> None:
        """Regression: a non-Docker failure after successful bring-up
        (e.g. create_preview_record raising) must still tear the stack down —
        no orphaned containers, and the original error propagates."""
        service = GitHubService(settings)

        mock_docker = _make_docker_mock(compose_file=COMPOSE_FILE_PATH)
        mock_docker._db = MagicMock()
        mock_docker._db.commit = AsyncMock()
        mock_docker.get_preview_by_pr = AsyncMock(return_value=None)
        mock_docker.compose_up = MagicMock(return_value=["c1", "c2"])
        mock_docker.attach_traefik = MagicMock(
            return_value="https://pr-42-ownerrepo.ephemeral.local"
        )
        # The "building" row persists; the post-provisioning write fails.
        mock_docker.upsert_preview_record = AsyncMock(
            side_effect=[None, RuntimeError("db down")]
        )
        mock_docker.update_preview_status = AsyncMock()
        mock_docker.compose_down = MagicMock()

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
            pytest.raises(RuntimeError, match="db down"),
        ):
            await service.create_preview(
                "owner", "repo", 42, "feature/x", "sha1",
                docker_service=mock_docker,
            )

        mock_docker.compose_down.assert_called_once_with(STACK_PROJECT)

    @pytest.mark.asyncio
    async def test_create_preview_single_image_when_no_compose(
        self, settings: Settings
    ) -> None:
        service = GitHubService(settings)

        mock_docker = _make_docker_mock(compose_file=None)
        mock_docker.build_image = AsyncMock(return_value="ephemeral-preview:sha1")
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
        labels = mock_docker.start_container.call_args[0][2]
        assert "traefik.http.routers.preview-owner-repo-b0a937-42.rule" in labels

    @pytest.mark.asyncio
    async def test_sync_calls_are_offloaded_to_executor(
        self, settings: Settings
    ) -> None:
        service = GitHubService(settings)

        real_loop = asyncio.get_running_loop()
        real_run_in_executor = real_loop.run_in_executor
        offloaded: list[str] = []

        def spying_run_in_executor(executor, fn, *args):  # type: ignore[no-untyped-def]
            # run_in_executor receives functools.partial wrappers now;
            # unwrap them so the offload assertion sees the real name.
            target = fn.func if isinstance(fn, partial) else fn
            offloaded.append(getattr(target, "__name__", str(target)))
            return real_run_in_executor(executor, fn, *args)

        fake_loop = SimpleNamespace(run_in_executor=spying_run_in_executor)

        mock_docker = _make_docker_mock(compose_file=COMPOSE_FILE_PATH)
        mock_docker.compose_up = MagicMock(return_value=["c1"])
        mock_docker.compose_up.__name__ = "compose_up"
        mock_docker.attach_traefik = MagicMock(
            return_value="https://pr-42-ownerrepo.ephemeral.local"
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

        assert "get_compose_file" in offloaded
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

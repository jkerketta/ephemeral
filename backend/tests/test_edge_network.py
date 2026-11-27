"""W2.1 / contract C2: per-preview edge network and Traefik attachment.

Traefik is connected to ``<project>_default`` after ``up`` (idempotent),
detached from ``<project>_*`` before any ``compose down`` or label sweep,
and re-attached by the reconciler. Docker is always mocked.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from docker.errors import APIError, NotFound
from pipeline_helpers import wire_pipeline
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.database import init_db
from app.services import docker as docker_module
from app.services import reconciler
from app.services.docker import DockerService, DockerServiceError
from app.services.github import GitHubService, _stack_project

PROJECT = "ephemeral-pr-7-owner-repo-b0a937"
EDGE = f"{PROJECT}_default"
SHA = "1" * 40


def _settings(**kw: Any) -> Settings:
    return Settings(github_app_id="1", github_webhook_secret="s", **kw)


def _traefik(networks: dict[str, Any] | None = None) -> MagicMock:
    container = MagicMock()
    container.id = "traefik-id"
    container.attrs = {"NetworkSettings": {"Networks": networks or {}}}
    return container


def _service(traefik: Any = None, **kw: Any) -> tuple[DockerService, MagicMock]:
    service = DockerService(settings=_settings(**kw))
    client = MagicMock()
    if isinstance(traefik, Exception):
        client.containers.get.side_effect = traefik
    else:
        client.containers.get.return_value = traefik or _traefik()
    service._client = client
    return service, client


class TestConnect:
    def test_connects_when_not_attached(self) -> None:
        service, client = _service(_traefik({"ephemeral-proxy": {}}))
        assert service._connect_traefik_sync(EDGE) is True
        client.containers.get.assert_called_once_with("traefik")
        client.api.connect_container_to_network.assert_called_once_with(
            "traefik-id", EDGE
        )

    def test_custom_container_name(self) -> None:
        service, client = _service(traefik_container="edge-proxy")
        service._connect_traefik_sync(EDGE)
        client.containers.get.assert_called_once_with("edge-proxy")

    def test_already_attached_is_a_noop(self) -> None:
        service, client = _service(_traefik({EDGE: {}}))
        assert service._connect_traefik_sync(EDGE) is False
        client.api.connect_container_to_network.assert_not_called()

    @pytest.mark.parametrize(
        "message",
        [
            "endpoint with name traefik already exists in network x",
            "container is already attached to network x",
        ],
    )
    def test_already_connected_race_is_success(self, message: str) -> None:
        service, client = _service()
        client.api.connect_container_to_network.side_effect = APIError(message)
        assert service._connect_traefik_sync(EDGE) is False

    def test_missing_traefik_raises(self) -> None:
        service, _ = _service(NotFound("no such container"))
        with pytest.raises(DockerServiceError, match="EPHEMERAL_TRAEFIK_CONTAINER"):
            service._connect_traefik_sync(EDGE)

    def test_missing_network_raises(self) -> None:
        service, client = _service()
        client.api.connect_container_to_network.side_effect = NotFound("network")
        with pytest.raises(DockerServiceError, match="not found"):
            service._connect_traefik_sync(EDGE)

    def test_other_daemon_error_raises(self) -> None:
        service, client = _service()
        client.api.connect_container_to_network.side_effect = APIError("boom")
        with pytest.raises(DockerServiceError, match="boom"):
            service._connect_traefik_sync(EDGE)

    @pytest.mark.parametrize("network", ["ephemeral-proxy", "ephemeral-control"])
    def test_reserved_networks_are_refused(self, network: str) -> None:
        service, client = _service()
        with pytest.raises(DockerServiceError, match="reserved"):
            service._connect_traefik_sync(network)
        client.containers.get.assert_not_called()

    async def test_async_wrapper_targets_the_edge_network(self) -> None:
        service, client = _service()
        assert await service.connect_traefik(PROJECT) is True
        client.api.connect_container_to_network.assert_called_once_with(
            "traefik-id", EDGE
        )


class TestDetach:
    def test_detaches_only_project_networks(self) -> None:
        nets = {
            "ephemeral-proxy": {},
            "ephemeral-control": {},
            EDGE: {},
            f"{PROJECT}_back": {},
            f"{PROJECT}x_default": {},  # another project sharing a prefix
            "ephemeral-pr-70-owner-repo-b0a937_default": {},
        }
        service, client = _service(_traefik(nets))
        assert service._detach_traefik_sync(PROJECT) == [f"{PROJECT}_back", EDGE]
        calls = client.api.disconnect_container_from_network.call_args_list
        assert [c.args for c in calls] == [
            ("traefik-id", f"{PROJECT}_back"),
            ("traefik-id", EDGE),
        ]
        assert all(c.kwargs == {"force": True} for c in calls)

    def test_reserved_networks_never_detached(self) -> None:
        service, client = _service(_traefik({"ephemeral-proxy": {}}))
        assert service._detach_traefik_sync("ephemeral") == []
        client.api.disconnect_container_from_network.assert_not_called()

    def test_missing_traefik_is_fine(self) -> None:
        service, _ = _service(NotFound("gone"))
        assert service._detach_traefik_sync(PROJECT) == []

    def test_daemon_down_is_logged_not_raised(self, caplog) -> None:  # type: ignore[no-untyped-def]
        service, _ = _service(APIError("daemon down"))
        assert service._detach_traefik_sync(PROJECT) == []
        assert "Cannot inspect Traefik" in caplog.text

    def test_client_creation_failure_is_logged_not_raised(self) -> None:
        service = DockerService(settings=_settings())
        with patch.object(
            service, "_get_client", side_effect=DockerServiceError("no daemon")
        ):
            assert service._detach_traefik_sync(PROJECT) == []

    def test_not_connected_and_vanished_networks_are_ignored(self, caplog) -> None:  # type: ignore[no-untyped-def]
        nets = {f"{PROJECT}_a": {}, f"{PROJECT}_b": {}, f"{PROJECT}_c": {}}
        service, client = _service(_traefik(nets))
        client.api.disconnect_container_from_network.side_effect = [
            APIError("container is not connected to network"),
            NotFound("network gone"),
            APIError("weird failure"),
        ]
        assert service._detach_traefik_sync(PROJECT) == []
        assert "weird failure" in caplog.text

    def test_garbled_attrs_mean_nothing_attached(self) -> None:
        container = MagicMock()
        container.attrs = {"NetworkSettings": {"Networks": ["not", "a", "dict"]}}
        service, client = _service(container)
        assert service._detach_traefik_sync(PROJECT) == []

    async def test_async_wrapper(self) -> None:
        service, _ = _service(_traefik({EDGE: {}}))
        assert await service.detach_traefik(PROJECT) == [EDGE]


class TestDetachBeforeEveryRemoval:
    def test_compose_down_detaches_first(self) -> None:
        service, client = _service(_traefik({EDGE: {}}))
        order: list[str] = []
        client.api.disconnect_container_from_network.side_effect = (
            lambda *a, **k: order.append("detach")
        )

        def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
            order.append("down")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch("app.services.docker.subprocess.run", side_effect=run):
            service.compose_down(PROJECT)
        assert order == ["detach", "down"]

    async def test_label_sweep_detaches_container_projects(self) -> None:
        service, client = _service(_traefik({EDGE: {}, "other_default": {}}))
        leftover = MagicMock()
        leftover.labels = {
            "ephemeral.managed": "true",
            "ephemeral.repo": "owner/repo",
            "ephemeral.pr": "7",
            "com.docker.compose.project": PROJECT,
        }
        unlabeled = MagicMock()
        unlabeled.labels = None
        client.containers.list.return_value = [leftover, unlabeled]
        assert await service.remove_labeled_previews("owner/repo", 7) == 1
        client.api.disconnect_container_from_network.assert_called_once_with(
            "traefik-id", EDGE, force=True
        )
        leftover.remove.assert_called_once_with(force=True, v=True)


class TestEnsureEdges:
    def test_counts_new_connections_and_swallows_failures(self, caplog) -> None:  # type: ignore[no-untyped-def]
        service, client = _service(_traefik({"a_default": {}}))
        client.api.connect_container_to_network.side_effect = [None, NotFound("gone")]
        assert service._ensure_traefik_edges_sync(["a", "b", "c", "b"]) == 1
        assert [c.args[1] for c in client.api.connect_container_to_network.call_args_list] == [
            "b_default", "c_default",
        ]
        assert "re-attach skipped" in caplog.text

    async def test_async_wrapper(self) -> None:
        service, _ = _service()
        assert await service.ensure_traefik_edges(["a"]) == 1


# --- pipeline: detach before up, connect after up, before the probe ---------


@pytest.fixture
def sessions(tmp_path: Path) -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'e.db'}", poolclass=NullPool
    )
    asyncio.run(init_db(engine))
    return async_sessionmaker(engine, expire_on_commit=False)


class TestPipelineOrder:
    async def _create(self, sessions, tmp_path: Path, **steps: Any):  # type: ignore[no-untyped-def]
        service = GitHubService(_settings())
        service.notifier = AsyncMock()
        order: list[str] = []
        async with sessions() as db:
            docker = DockerService(settings=service._settings, db_session=db)
            wire_pipeline(service, docker, tmp_path)
            for name in ("compose_build", "detach_traefik", "compose_up_wait",
                         "connect_traefik", "wait_ready"):
                mock = steps.get(name) or AsyncMock()
                mock.side_effect = _record(order, name, mock.side_effect)
                setattr(docker, name, mock)
            result = await service.create_preview(
                "owner", "repo", 7, "main", SHA, docker_service=docker
            )
        return result, docker, order

    async def test_order(self, sessions, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        result, docker, order = await self._create(sessions, tmp_path)
        assert result["status"] == "created"
        assert order == [
            "compose_build", "detach_traefik", "compose_up_wait",
            "connect_traefik", "wait_ready",
        ]
        project = _stack_project("owner/repo", 7)
        docker.detach_traefik.assert_awaited_once_with(project)
        docker.connect_traefik.assert_awaited_once_with(project)
        override = Path(docker.compose_build.call_args.args[1][1])
        assert override.exists() is False  # temp dir cleaned up

    async def test_override_routes_via_project_edge(self, sessions, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        seen: list[str] = []

        async def build(project, files, cwd, env_file=None, builder=None):  # type: ignore[no-untyped-def]
            seen.append(Path(files[1]).read_text())

        await self._create(sessions, tmp_path, compose_build=AsyncMock(side_effect=build))
        project = _stack_project("owner/repo", 7)
        assert f'"traefik.docker.network": "{project}_default"' in seen[0]
        assert f'name: "{project}_default"' in seen[0]
        assert "ephemeral-proxy" not in seen[0]

    async def test_connect_failure_fails_and_cleans_up(self, sessions, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        result, docker, order = await self._create(
            sessions, tmp_path,
            connect_traefik=AsyncMock(side_effect=DockerServiceError("no traefik")),
        )
        assert result["status"] == "failed"
        assert "wait_ready" not in order
        docker.compose_down.assert_called_once_with(_stack_project("owner/repo", 7))


def _record(order: list[str], name: str, inner: Any) -> Any:
    async def side_effect(*args: Any, **kwargs: Any) -> Any:
        order.append(name)
        if inner is None:
            return None
        if isinstance(inner, BaseException):
            raise inner
        result = inner(*args, **kwargs)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    return side_effect


# --- reconciler re-attach -----------------------------------------------------


def _rec_docker(containers: list[dict[str, Any]]) -> MagicMock:
    docker = MagicMock()
    docker.list_managed_containers = AsyncMock(return_value=containers)
    docker.sweep_stale_images = AsyncMock(return_value=[])
    docker.prune_build_cache = AsyncMock()
    docker.ensure_traefik_edges = AsyncMock(return_value=2)
    docker.gc_builders = AsyncMock(return_value=[])
    return docker


def _c(project: str | None, status: str = "running") -> dict[str, Any]:
    return {"id": "x", "repo": "o/r", "pr": 1, "project": project, "status": status}


class TestReconcilerReattach:
    async def _run(self, sessions, docker):  # type: ignore[no-untyped-def]
        return await reconciler.run_once(
            _settings().model_copy(update={"min_free_gb": 0, "preview_ttl_hours": 0}),
            session_factory=sessions,
            docker_service=docker,
            github_service=MagicMock(),
        )

    async def test_reattaches_running_projects(self, sessions) -> None:  # type: ignore[no-untyped-def]
        docker = _rec_docker([_c("b"), _c("a"), _c("a"), _c("z", "exited"), _c(None)])
        counts = await self._run(sessions, docker)
        docker.ensure_traefik_edges.assert_awaited_once_with(["a", "b"])
        assert counts["traefik_attached"] == 2

    async def test_nothing_live_means_no_call(self, sessions) -> None:  # type: ignore[no-untyped-def]
        docker = _rec_docker([_c("z", "exited")])
        counts = await self._run(sessions, docker)
        docker.ensure_traefik_edges.assert_not_awaited()
        assert counts["traefik_attached"] == 0

    async def test_failure_is_isolated(self, sessions) -> None:  # type: ignore[no-untyped-def]
        docker = _rec_docker([_c("a")])
        docker.ensure_traefik_edges = AsyncMock(side_effect=RuntimeError("down"))
        counts = await self._run(sessions, docker)
        assert counts["errors"] == 1
        docker.sweep_stale_images.assert_awaited_once()

    async def test_listing_failure_skips_reattach(self, sessions) -> None:  # type: ignore[no-untyped-def]
        docker = _rec_docker([])
        docker.list_managed_containers = AsyncMock(side_effect=DockerServiceError("x"))
        await self._run(sessions, docker)
        docker.ensure_traefik_edges.assert_not_awaited()


def test_module_has_no_shared_proxy_attach() -> None:
    assert not hasattr(DockerService, "_ensure_network")
    assert docker_module.edge_network(PROJECT) == EDGE

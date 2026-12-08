"""B2: one compose pipeline (S2, S5, R9, R11, R12) — compose resolution,
the two-pass policy, build/up/probe commands, and create_preview's state
machine + notifier contract (upsert, superseded skip, last-good kept)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pipeline_helpers import TOKEN, web_model, wire_pipeline
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.database import init_db
from app.models import PreviewEnvironment
from app.services import docker as docker_module
from app.services.docker import (
    SYNTH_COMPOSE_NAME,
    DockerService,
    DockerServiceError,
    SupersededError,
    resolve_compose_file,
)
from app.services.github import (
    GitHubAPIError,
    GitHubService,
    _legacy_stack_project,
    _stack_project,
)

REPO = "owner/repo"
SHA1, SHA2 = "1" * 40, "2" * 40


@pytest.fixture
def settings() -> Settings:
    return Settings(github_app_id="1", github_webhook_secret="s")


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_module, "_SUBPROCESS_HOME", str(tmp_path / "home"))


def _ok(stdout: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([], 0, stdout, b"")


# --- compose resolution ------------------------------------------------------


class TestResolveCompose:
    def test_repo_compose_file_wins(self, tmp_path: Path) -> None:
        (tmp_path / "Dockerfile").write_text("FROM scratch\n")
        (tmp_path / "docker-compose.yml").write_text("services: {}\n")
        assert resolve_compose_file(tmp_path, 3000) == tmp_path / "docker-compose.yml"

    def test_dockerfile_only_gets_synthesized_compose(self, tmp_path: Path) -> None:
        (tmp_path / "Dockerfile").write_text("FROM scratch\n")
        path = resolve_compose_file(tmp_path, 4321)
        assert path == tmp_path / SYNTH_COMPOSE_NAME
        import yaml

        assert yaml.safe_load(path.read_text()) == {
            "services": {
                "web": {
                    "build": ".",
                    "labels": {"ephemeral.web": "true"},
                    "environment": {"PORT": "4321"},
                }
            }
        }

    def test_preplaced_symlink_is_replaced_not_followed(self, tmp_path: Path) -> None:
        victim = tmp_path / "victim.txt"
        victim.write_text("keep")
        checkout = tmp_path / "repo"
        checkout.mkdir()
        (checkout / "Dockerfile").write_text("FROM scratch\n")
        (checkout / SYNTH_COMPOSE_NAME).symlink_to(victim)
        path = resolve_compose_file(checkout, 3000)
        assert not path.is_symlink()
        assert victim.read_text() == "keep"

    def test_neither_fails_with_reason(self, tmp_path: Path) -> None:
        with pytest.raises(
            DockerServiceError, match="no compose file or Dockerfile in repository root"
        ):
            resolve_compose_file(tmp_path, 3000)

    @pytest.mark.parametrize("name", ["compose.yaml", "Dockerfile"])
    def test_symlink_out_of_checkout_is_rejected(self, tmp_path: Path, name: str) -> None:
        secret = tmp_path / "github-app.pem"
        secret.write_text("-----BEGIN PRIVATE KEY-----")
        checkout = tmp_path / "repo"
        checkout.mkdir()
        (checkout / name).symlink_to(secret)
        with pytest.raises(DockerServiceError, match="outside the checkout"):
            resolve_compose_file(checkout, 3000)


# --- two-pass policy ---------------------------------------------------------


class TestPrepareCompose:
    def _checkout(self, tmp_path: Path, body: str) -> Path:
        checkout = tmp_path / "repo"
        checkout.mkdir()
        (checkout / "compose.yaml").write_text(body)
        return checkout

    def test_runs_config_with_minimal_env_and_explicit_env_file(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        checkout = self._checkout(
            tmp_path, "services:\n  web:\n    image: a\n    labels: [ephemeral.web=true]\n"
        )
        env_file = tmp_path / "gen" / "compose.env"
        model = web_model("proj")
        with patch(
            "app.services.docker.subprocess.run",
            return_value=_ok(json.dumps(model).encode()),
        ) as run:
            compose, got = DockerService(settings=settings)._prepare_compose_sync(
                checkout, "proj", REPO, env_file
            )
        assert compose == checkout / "compose.yaml" and got == model
        cmd = run.call_args.args[0]
        assert cmd == [
            "docker", "compose", "-p", "proj", "--env-file", str(env_file),
            "-f", str(checkout / "compose.yaml"), "config", "--format", "json",
        ]
        assert run.call_args.kwargs["cwd"] == checkout
        assert run.call_args.kwargs["timeout"] == 60
        assert "GITHUB_WEBHOOK_SECRET" not in run.call_args.kwargs["env"]

    def test_normalized_violation_rejects(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        """Passes the raw pass (value hidden behind interpolation) but the
        resolved model shows the bind → rejected by pass 2."""
        checkout = self._checkout(tmp_path, "services:\n  web:\n    image: a\n")
        model = web_model(
            "proj",
            volumes=[{"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}],
        )
        with patch(
            "app.services.docker.subprocess.run",
            return_value=_ok(json.dumps(model).encode()),
        ):
            with pytest.raises(DockerServiceError, match="rejected by the preview policy.*bind"):
                DockerService(settings=settings)._prepare_compose_sync(checkout, "proj", REPO)

    def test_missing_web_label_rejects_even_when_trusted(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        settings.compose_trusted_repos = REPO
        checkout = self._checkout(tmp_path, "services:\n  web:\n    image: a\n")
        model = {"name": "proj", "services": {"web": {"image": "a"}}}
        with patch(
            "app.services.docker.subprocess.run",
            return_value=_ok(json.dumps(model).encode()),
        ):
            with pytest.raises(DockerServiceError, match="exactly one service"):
                DockerService(settings=settings)._prepare_compose_sync(checkout, "proj", REPO)

    @pytest.mark.parametrize(
        ("result", "match"),
        [
            (_ok(b"not json"), "invalid JSON"),
            (_ok(b"[]"), "no project"),
            (subprocess.CalledProcessError(15, ["docker"], b"", b"yaml: bad"), r"config failed \(exit 15\)"),
            (subprocess.TimeoutExpired(["docker"], 60), "timed out after 60s"),
            (OSError("no docker"), "could not run"),
        ],
    )
    def test_config_errors(
        self, settings: Settings, tmp_path: Path, result: Any, match: str
    ) -> None:
        checkout = self._checkout(tmp_path, "services:\n  web:\n    image: a\n")
        kwargs = {"side_effect": result} if isinstance(result, BaseException) else {"return_value": result}
        with patch("app.services.docker.subprocess.run", **kwargs):
            with pytest.raises(DockerServiceError, match=match):
                DockerService(settings=settings)._prepare_compose_sync(checkout, "proj", REPO)

    def test_called_process_error_carries_output(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        checkout = self._checkout(tmp_path, "services:\n  web:\n    image: a\n")
        err = subprocess.CalledProcessError(1, ["docker"], b"out\n", b"err\n")
        with patch("app.services.docker.subprocess.run", side_effect=err):
            with pytest.raises(DockerServiceError) as exc_info:
                DockerService(settings=settings)._prepare_compose_sync(checkout, "proj", REPO)
        assert exc_info.value.output == b"out\nerr\n"

    async def test_async_wrapper(self, settings: Settings, tmp_path: Path) -> None:
        service = DockerService(settings=settings)
        service._prepare_compose_sync = MagicMock(return_value=("f", {}))  # type: ignore[method-assign]
        assert await service.prepare_compose(tmp_path, "p", REPO) == ("f", {})


# --- build / up / probe ------------------------------------------------------


class TestBuildAndUp:
    async def test_build_and_up_commands(self, settings: Settings, tmp_path: Path) -> None:
        files = [tmp_path / "compose.yaml", tmp_path / "override.yml"]
        env_file = tmp_path / "compose.env"
        with patch("app.services.docker.subprocess.run", return_value=_ok()) as run:
            service = DockerService(settings=settings)
            service._client = MagicMock()
            service._client.containers.list.return_value = []
            await service.compose_build("proj", files, tmp_path, env_file)
            await service.compose_up_wait("proj", files, tmp_path, env_file, expected={})
        base = [
            "docker", "compose", "-p", "proj", "--env-file", str(env_file),
            "-f", str(files[0]), "-f", str(files[1]),
        ]
        build, create, up = run.call_args_list
        assert build.args[0] == [*base, "build", "--pull"]
        assert build.kwargs["timeout"] == 900
        assert create.args[0] == [
            *base, "up", "--no-start", "--no-build", "--pull", "never", "--remove-orphans",
        ]
        assert up.args[0] == [
            *base, "up", "-d", "--no-build", "--no-recreate", "--pull", "never",
            "--remove-orphans", "--wait", "--wait-timeout", "180",
        ]
        assert up.kwargs["timeout"] == 180 + 300
        assert all(c.kwargs["cwd"] == tmp_path for c in run.call_args_list)

    def test_build_timeout_keeps_partial_output(self, settings: Settings, tmp_path: Path) -> None:
        err = subprocess.TimeoutExpired(["docker"], 900, output=b"step 1", stderr=b"step 2")
        with patch("app.services.docker.subprocess.run", side_effect=err):
            with pytest.raises(DockerServiceError, match="build timed out after 900s") as exc_info:
                DockerService(settings=settings)._compose_build_sync("p", [], tmp_path, None)
        assert exc_info.value.output == b"step 1step 2"


def _probe_client(responses: list[Any], seen: list[httpx.Request]):
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        item = responses.pop(0) if len(responses) > 1 else responses[0]
        if isinstance(item, Exception):
            raise item
        return item

    return lambda **kw: real(transport=httpx.MockTransport(handler), **kw)


class TestReadinessProbe:
    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(docker_module, "READY_POLL_INTERVAL", 0)

    async def test_waits_past_traefik_404_and_5xx(self, settings: Settings) -> None:
        seen: list[httpx.Request] = []
        responses = [
            httpx.ConnectError("refused"),
            httpx.Response(404, text="404 page not found\n"),
            httpx.Response(502, text="Bad Gateway"),
            httpx.Response(404, text="app's own not found"),
        ]
        with patch("app.services.docker.httpx.AsyncClient", _probe_client(responses, seen)):
            await DockerService(settings=settings).wait_ready("pr-1-x.ephemeral.local", 5)
        assert len(seen) == 4
        assert {str(r.url) for r in seen} == {"http://traefik/"}
        assert {r.headers["host"] for r in seen} == {"pr-1-x.ephemeral.local"}

    async def test_timeout_raises_ready_failure(self, settings: Settings) -> None:
        seen: list[httpx.Request] = []
        responses = [httpx.Response(503)]
        with patch("app.services.docker.httpx.AsyncClient", _probe_client(responses, seen)):
            with pytest.raises(
                DockerServiceError, match="preview did not become ready: HTTP 503"
            ):
                await DockerService(settings=settings).wait_ready("h", 0)


# --- create_preview state machine -------------------------------------------


@pytest.fixture
def sessions(tmp_path: Path) -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'p.db'}", poolclass=NullPool
    )
    asyncio.run(init_db(engine))
    return async_sessionmaker(engine, expire_on_commit=False)


async def _row(sessions: async_sessionmaker[AsyncSession]) -> PreviewEnvironment | None:
    async with sessions() as other:
        return (await other.execute(select(PreviewEnvironment))).scalar_one_or_none()


async def _seed(sessions: async_sessionmaker[AsyncSession], **fields: Any) -> None:
    async with sessions() as db:
        db.add(PreviewEnvironment(
            pr_number=42, repository=REPO, branch="main",
            commit_sha=fields.get("served_sha") or SHA1, **fields,
        ))
        await db.commit()


def _service(settings: Settings) -> GitHubService:
    service = GitHubService(settings)
    service.notifier = AsyncMock()
    return service


async def _create(
    service: GitHubService,
    sessions: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    sha: str,
    **steps: Any,
) -> tuple[dict[str, Any], DockerService]:
    async with sessions() as db:
        docker = DockerService(settings=service._settings, db_session=db)
        wire_pipeline(service, docker, tmp_path)
        for name, mock in steps.items():
            setattr(docker, name, mock)
        result = await service.create_preview(
            "owner", "repo", 42, "main", sha, docker_service=docker
        )
    return result, docker


GOOD_URL = "http://pr-42-owner-repo-b0a937.ephemeral.local"


class TestCreatePreviewStates:
    async def test_success_notifies_building_then_ready(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        service = _service(settings)
        result, docker = await _create(service, sessions, tmp_path, SHA1)
        assert result == {"status": "created", "preview_url": GOOD_URL, "container_id": None}
        row = await _row(sessions)
        assert (row.status, row.served_sha, row.url, row.stack) == ("running", SHA1, GOOD_URL, True)
        service.notifier.building.assert_awaited_once()
        ctx = service.notifier.building.call_args.args[0]
        assert (ctx.owner, ctx.repo, ctx.pr_number, ctx.sha) == ("owner", "repo", 42, SHA1)
        assert ctx.record.id == row.id
        url, duration = service.notifier.ready.call_args.args[1:]
        assert url == GOOD_URL and duration >= 0
        service.notifier.failed.assert_not_awaited()
        # Pipeline order and arguments.
        assert docker.fetch_pr_head.call_args.args[:4] == ("owner", "repo", 42, SHA1)
        project = _stack_project(REPO, 42)
        compose_file, override = docker.compose_build.call_args.args[1]
        assert docker.compose_build.call_args.args[0] == project
        assert override.parent != docker.fetch_pr_head.call_args.args[4]
        assert not str(override).startswith(str(docker.fetch_pr_head.call_args.args[4]))
        docker.compose_up_wait.assert_awaited_once()
        docker.wait_ready.assert_awaited_once_with(GOOD_URL.removeprefix("http://"))

    async def test_override_carries_row_id(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        seen: list[str] = []

        async def build(project, files, cwd, env_file=None, builder=None):
            seen.append(Path(files[1]).read_text())

        service = _service(settings)
        await _create(service, sessions, tmp_path, SHA1, compose_build=AsyncMock(side_effect=build))
        row = await _row(sessions)
        assert f'"ephemeral.preview_id": "{row.id}"' in seen[0]
        assert f'"ephemeral.sha": "{SHA1}"' in seen[0]

    async def test_same_sha_running_is_idempotent(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        await _seed(sessions, status="running", served_sha=SHA1, url=GOOD_URL, stack=True)
        service = _service(settings)
        result, docker = await _create(service, sessions, tmp_path, SHA1)
        assert result["status"] == "created" and result["preview_url"] == GOOD_URL
        docker.fetch_pr_head.assert_not_awaited()
        service.notifier.building.assert_not_awaited()

    async def test_superseded_is_silent_and_restores_row(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        await _seed(sessions, status="running", served_sha=SHA1, url=GOOD_URL, stack=True)
        service = _service(settings)
        result, docker = await _create(
            service, sessions, tmp_path, SHA2,
            fetch_pr_head=AsyncMock(side_effect=SupersededError(SHA2, "3" * 40)),
        )
        assert result["status"] == "superseded"
        service.notifier.failed.assert_not_awaited()
        service.notifier.ready.assert_not_awaited()
        docker.compose_build.assert_not_awaited()
        row = await _row(sessions)
        assert (row.status, row.commit_sha, row.served_sha) == ("running", SHA1, SHA1)

    async def test_build_failure_keeps_last_good_preview(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        await _seed(sessions, status="running", served_sha=SHA1, url=GOOD_URL, stack=True)
        service = _service(settings)
        output = ("\x1b[31m" + "\n".join(f"line {i}" for i in range(80)) + f"\nauth {TOKEN}\n").encode()
        result, docker = await _create(
            service, sessions, tmp_path, SHA2,
            compose_build=AsyncMock(
                side_effect=DockerServiceError(f"build failed {TOKEN}", output=output)
            ),
        )
        assert result["status"] == "failed"
        docker.compose_down.assert_not_called()  # previous containers keep serving
        docker.compose_up_wait.assert_not_awaited()
        row = await _row(sessions)
        assert (row.status, row.commit_sha, row.served_sha) == ("failed", SHA2, SHA1)
        assert row.failure_reason == "build failed ***"
        lines = row.log_tail.splitlines()
        assert len(lines) == 50 and lines[-1] == "auth ***"
        assert TOKEN not in row.log_tail and "\x1b" not in row.log_tail
        ctx, reason, tail = service.notifier.failed.call_args.args
        assert reason == "build failed ***" and tail == row.log_tail
        assert service.notifier.failed.call_args.kwargs == {
            "last_good_url": GOOD_URL, "last_good_sha": SHA1,
        }

    async def test_up_failure_replaced_containers_so_no_last_good(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        await _seed(sessions, status="running", served_sha=SHA1, url=GOOD_URL, stack=True)
        service = _service(settings)
        result, docker = await _create(
            service, sessions, tmp_path, SHA2,
            compose_up_wait=AsyncMock(
                side_effect=DockerServiceError("docker compose up failed (exit 1)", output=b"unhealthy")
            ),
        )
        assert result["status"] == "failed"
        row = await _row(sessions)
        assert row.failure_reason == "preview did not become ready: docker compose up failed (exit 1)"
        assert row.log_tail == "unhealthy" and row.served_sha is None
        assert service.notifier.failed.call_args.kwargs == {
            "last_good_url": None, "last_good_sha": None,
        }
        docker.compose_down.assert_not_called()

    async def test_first_attempt_failure_tears_down_half_stack(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        service = _service(settings)
        result, docker = await _create(
            service, sessions, tmp_path, SHA1,
            wait_ready=AsyncMock(side_effect=DockerServiceError("preview did not become ready: HTTP 502")),
        )
        assert result["status"] == "failed"
        docker.compose_down.assert_called_once_with(_stack_project(REPO, 42))
        row = await _row(sessions)
        assert row.status == "failed" and row.served_sha is None

    async def test_policy_failure_touches_no_containers(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        service = _service(settings)
        result, docker = await _create(
            service, sessions, tmp_path, SHA1,
            prepare_compose=AsyncMock(side_effect=DockerServiceError("rejected: ports")),
        )
        assert result["status"] == "failed"
        docker.compose_down.assert_not_called()
        assert (await _row(sessions)).failure_reason == "rejected: ports"

    async def test_token_failure_is_a_pipeline_failure(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        service = _service(settings)
        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            wire_pipeline(service, docker, tmp_path)
            service.get_fetch_token = AsyncMock(  # type: ignore[method-assign]
                side_effect=GitHubAPIError("Failed to get installation: 404", 404)
            )
            result = await service.create_preview(
                "owner", "repo", 42, "main", SHA1, docker_service=docker
            )
        assert result["status"] == "failed"
        docker.fetch_pr_head.assert_not_awaited()
        assert (await _row(sessions)).failure_reason.startswith(
            "could not obtain a GitHub installation token"
        )

    async def test_legacy_single_image_row_is_migrated(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        await _seed(
            sessions, status="running", container_id="legacy-cid-123",
            image_tag="ephemeral-preview:old", stack=False, url="https://old",
        )
        service = _service(settings)
        result, docker = await _create(service, sessions, tmp_path, SHA2)
        assert result["status"] == "created"
        docker.stop_container.assert_awaited_once_with("legacy-cid-123")
        row = await _row(sessions)
        assert (row.container_id, row.image_tag, row.stack) == (None, None, True)

    async def test_legacy_stop_failure_is_best_effort(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        await _seed(sessions, status="running", container_id="legacy", stack=False)
        service = _service(settings)
        result, _ = await _create(
            service, sessions, tmp_path, SHA2,
            stop_container=AsyncMock(side_effect=DockerServiceError("gone")),
        )
        assert result["status"] == "created"

    async def test_raising_notifier_never_unwinds(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        service = _service(settings)
        service.notifier.building.side_effect = RuntimeError("buggy notifier")
        service.notifier.ready.side_effect = RuntimeError("buggy notifier")
        result, docker = await _create(service, sessions, tmp_path, SHA1)
        assert result["status"] == "created"
        docker.compose_down.assert_not_called()
        assert (await _row(sessions)).status == "running"

    async def test_without_db_session(self, settings: Settings, tmp_path: Path) -> None:
        service = _service(settings)
        made = MagicMock()
        made._db = None
        wire_pipeline(service, made, tmp_path)
        made.compose_build = AsyncMock(side_effect=DockerServiceError("x"))
        with patch("app.services.docker.DockerService", return_value=made):
            result = await service.create_preview("owner", "repo", 42, "main", SHA1)
        assert result["status"] == "failed"
        ctx = service.notifier.failed.call_args.args[0]
        assert ctx.record is None
        made.compose_down.assert_called_once()


class TestTeardownNotifies:
    async def test_removed_after_compose_down_and_sweep(
        self, settings: Settings, sessions, tmp_path: Path
    ) -> None:
        await _seed(sessions, status="running", served_sha=SHA1, url=GOOD_URL, stack=True, comment_id=9)
        service = _service(settings)
        order: list[str] = []
        async with sessions() as db:
            docker = DockerService(settings=settings, db_session=db)
            docker.compose_down = MagicMock(side_effect=lambda p: order.append(f"down:{p}"))  # type: ignore[method-assign]
            docker.remove_labeled_previews = AsyncMock(  # type: ignore[method-assign]
                side_effect=lambda *a: order.append("sweep") or 2
            )
            service.notifier.removed.side_effect = lambda ctx: order.append(f"removed:{ctx.record.comment_id}")
            result = await service.teardown_preview("owner", "repo", 42, docker_service=docker)
            await db.commit()
        assert result == {"status": "torn_down", "message": "Preview environment removed"}
        assert order == [
            f"down:{_stack_project(REPO, 42)}",
            f"down:{_legacy_stack_project(REPO, 42)}",
            "sweep",
            "removed:9",
        ]
        ctx = service.notifier.removed.call_args.args[0]
        assert ctx.sha == SHA1
        assert await _row(sessions) is None

    async def test_labeled_leftovers_without_row_still_notify(
        self, settings: Settings
    ) -> None:
        service = _service(settings)
        docker = MagicMock()
        docker._db = None
        docker.compose_down = MagicMock()
        docker.remove_labeled_previews = AsyncMock(return_value=1)
        result = await service.teardown_preview("owner", "repo", 42, docker_service=docker)
        assert result["status"] == "torn_down"
        ctx = service.notifier.removed.call_args.args[0]
        assert ctx.record is None and ctx.sha == ""


def test_no_single_image_path_left() -> None:
    """B2 deleted the docker-py build/run path and the recreate."""
    for name in (
        # The pre-V2 web-container recreate, spelled split so doc greps for
        # the removed name stay clean.
        "attach" "_traefik", "_build_image_at", "_build_image_sync", "build_image",
        "_start_container_sync", "start_container", "compose_up", "has_compose",
        "clone_repo", "_clone_repo_sync",
    ):
        assert not hasattr(DockerService, name), name
    for name in ("traefik_labels", "_volumes_from_mounts", "_web_port_from_config"):
        assert not hasattr(docker_module, name), name
    assert os.path.basename(docker_module.__file__) == "docker.py"

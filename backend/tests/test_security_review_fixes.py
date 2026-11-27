"""Regression tests for the v0.1 security review (C1, H1-H4, L2-L4).

C1  a PR could tag its build as any local image (the backend, Traefik)
    and run planted images: the override forces built-image names and
    pull policies, the normalized pass denies reserved refs, builds --pull.
H1  routing hijack through image/build labels: sidecars get
    traefik.enable=false, build.labels are policed and every image and
    created container is label-checked before anything starts.
H2/H3  builds ran in the daemon's BuildKit on the host network: they now
    run in per-repo docker-container builders on the guarded bridge.
H4  allowlists applied to fork PRs: they now need a same-repo PR.
L2  label_file is refused before `compose config` reads it.
L3  service count cap.  L4  fetch token scoped to one repo, contents:read.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import yaml
from docker.errors import APIError, NotFound
from pipeline_helpers import web_model, wire_pipeline

from app.config import Settings
from app.services import docker as docker_module
from app.services import policy
from app.services.docker import (
    BUILD_BRIDGE,
    BUILD_NETWORK,
    BUILDER_ENV_KEY,
    DockerService,
    DockerServiceError,
    LabelPolicyError,
    _subprocess_env,
    builder_container_name,
    builder_name,
    built_image_name,
    compose_privilege_violations,
    expected_container_labels,
    image_ref_violation,
    label_policy_violations,
    normalized_policy_violations,
    render_override,
)
from app.services.github import GitHubService, _stack_project

REPO = "owner/repo"
SHA = "c" * 40


def _settings(**kw: Any) -> Settings:
    return Settings(github_app_id="1", github_webhook_secret="s").model_copy(update=kw)


NAMING: dict[str, Any] = {
    "repo_full_name": REPO,
    "pr_number": 7,
    "sha": SHA,
    "preview_id": "row",
    "router": "preview-x-7",
    "hostname": "pr-7-x.example.test",
    "project": "proj",
}


def _stack() -> dict[str, Any]:
    model = web_model(build={"context": "/c"})
    model["services"]["db"] = {"image": "postgres:16", "labels": {"x": "y"}}
    model["services"]["worker"] = {"build": {"context": "/c"}}
    return model


def _override(model: dict[str, Any] | None = None, settings: Settings | None = None, **kw: Any) -> dict[str, Any]:
    text = render_override(model or _stack(), settings=settings or _settings(), **{**NAMING, **kw})
    return yaml.safe_load(text.replace("!reset ", ""))


def _expected(model: dict[str, Any] | None = None, settings: Settings | None = None) -> dict[str, dict[str, str]]:
    return expected_container_labels(model or _stack(), settings=settings or _settings(), **NAMING)


# --- C1: image names, pull policies, deny list, --pull ----------------------


class TestForcedImages:
    def test_built_services_get_project_image_and_never_pull(self) -> None:
        services = _override()["services"]
        assert services["web"]["image"] == "proj-web"
        assert services["worker"]["image"] == "proj-worker"
        assert services["web"]["pull_policy"] == "never"
        assert services["db"]["pull_policy"] == "always"
        assert "image" not in services["db"]

    def test_user_image_on_built_service_is_overridden(self) -> None:
        model = web_model(build={"context": "/c"}, image="ghcr.io/jkerketta/ephemeral-backend:0.1.0")
        assert _override(model)["services"]["web"]["image"] == "proj-web"

    @pytest.mark.parametrize(
        ("service", "expected"),
        [("web", "proj-web"), ("my_svc", "proj-my_svc"), ("Web", "web"), ("a..b", "a-b")],
    )
    def test_built_image_name_is_a_valid_distinct_ref(self, service: str, expected: str) -> None:
        name = built_image_name("proj", service)
        if expected.startswith("proj-"):
            assert name == expected
        else:  # rewritten names get a hash and never collide with the plain one
            assert name.startswith(f"proj-{expected}-") and name == name.lower() and ".." not in name
            assert name != built_image_name("proj", expected)


class TestImageDenyList:
    @pytest.mark.parametrize(
        "ref",
        [
            "ephemeral-pr-1-a-b-abc123-web",
            "ephemeral-e2e-backend:local",
            "ephemeral-preview:deadbeef",
            "ghcr.io/jkerketta/ephemeral-backend:0.1.0",
            "ghcr.io/someone/ephemeral-backend",
            "traefik:v3.7.13",
            "docker.io/library/traefik",
            "index.docker.io/library/traefik:v3@sha256:" + "a" * 64,
            "cloudflare/cloudflared:latest",
            "registry.example.com/mirror/eph-backend:1",
            "localhost:5000/x",
            "192.168.1.5:5000/x",
            "[::1]:5000/x",
        ],
    )
    def test_reserved_or_local_refs_are_denied(self, ref: str) -> None:
        settings = _settings(backend_image="registry.example.com/mirror/eph-backend")
        assert image_ref_violation(ref, settings)

    @pytest.mark.parametrize("ref", ["postgres:16", "node:20", "ghcr.io/acme/app:1", "redis"])
    def test_ordinary_refs_are_allowed(self, ref: str) -> None:
        assert image_ref_violation(ref, _settings()) is None

    def test_normalized_pass_rejects_reserved_image(self, tmp_path: Path) -> None:
        model = web_model(image="ghcr.io/jkerketta/ephemeral-backend:0.1.0")
        violations = normalized_policy_violations(model, tmp_path, _settings())
        assert any("is reserved" in v for v in violations)

    def test_built_services_own_default_name_is_allowed(self, tmp_path: Path) -> None:
        model = web_model(project="ephemeral-pr-1-o-r-abc123", image="ephemeral-pr-1-o-r-abc123-web",
                          build={"context": str(tmp_path)})
        assert normalized_policy_violations(model, tmp_path, _settings()) == []

    def test_sidecar_cannot_run_another_previews_image(self, tmp_path: Path) -> None:
        model = web_model()
        model["services"]["side"] = {"image": "ephemeral-pr-2-x-y-def456-web"}
        assert any("side" in v and "reserved" in v
                   for v in normalized_policy_violations(model, tmp_path, _settings()))


def _ok(stdout: bytes = b"") -> MagicMock:
    return MagicMock(returncode=0, stdout=stdout, stderr=b"")


class TestBuildCommand:
    def test_build_pulls_and_selects_builder(self, tmp_path: Path) -> None:
        service = DockerService(settings=_settings())
        with patch("app.services.docker.subprocess.run", return_value=_ok()) as run:
            service._compose_build_sync("proj", [tmp_path / "c.yml"], tmp_path, None, "ephemeral-b-x")
        cmd = run.call_args.args[0]
        assert cmd[-4:] == ["build", "--pull", "--builder", "ephemeral-b-x"]
        assert run.call_args.kwargs["env"][BUILDER_ENV_KEY] == "ephemeral-b-x"

    def test_daemon_mode_build_has_no_builder(self, tmp_path: Path) -> None:
        service = DockerService(settings=_settings())
        with patch("app.services.docker.subprocess.run", return_value=_ok()) as run:
            service._compose_build_sync("proj", [], tmp_path, None)
        assert run.call_args.args[0][-2:] == ["build", "--pull"]
        assert BUILDER_ENV_KEY not in run.call_args.kwargs["env"]


# --- H1: labels ---------------------------------------------------------------


class TestLabelOverride:
    def test_sidecars_are_never_routable(self) -> None:
        services = _override()["services"]
        for name in ("db", "worker"):
            traefik = {k: v for k, v in services[name]["labels"].items() if k.startswith("traefik.")}
            assert traefik == {"traefik.enable": "false"}
        assert services["web"]["labels"]["traefik.enable"] == "true"

    def test_expected_labels_are_unescaped(self) -> None:
        settings = _settings(preview_basic_auth="u:$apr1$x$y")
        expected = _expected(settings=settings)
        users = expected["web"]["traefik.http.middlewares.ephemeral-preview-auth.basicauth.users"]
        assert users == "u:$apr1$x$y"
        assert expected["db"]["traefik.enable"] == "false"
        assert expected["web"]["traefik.docker.network"] == "proj_default"

    @pytest.mark.parametrize(
        "label",
        ["traefik.http.routers.evil.rule", "Traefik.Enable", "ephemeral.preview", "com.docker.compose.project"],
    )
    def test_build_labels_are_policed(self, tmp_path: Path, label: str) -> None:
        model = web_model(build={"context": str(tmp_path), "labels": {label: "x"}})
        assert any("build label" in v for v in normalized_policy_violations(model, tmp_path, _settings()))

    def test_harmless_build_labels_pass(self, tmp_path: Path) -> None:
        model = web_model(build={"context": str(tmp_path), "labels": ["org.example.team=web"]})
        assert normalized_policy_violations(model, tmp_path, _settings()) == []


class TestLabelPolicy:
    def _web(self, **extra: str) -> list[str]:
        expected = _expected()["web"]
        return label_policy_violations("web", {**expected, **extra}, expected)

    def test_exact_server_labels_pass(self) -> None:
        assert self._web(**{"org.opencontainers.image.title": "x", "ephemeral.port": "3000"}) == []

    @pytest.mark.parametrize(
        "extra",
        [
            {"traefik.http.routers.evil.rule": "HostRegexp(`.+`)"},
            {"traefik.http.routers.evil.service": "api@internal"},
            {"Traefik.http.routers.preview-x-7.priority": "1000"},
            {"ephemeral.e2e": "true"},
            {"Ephemeral.Port": "1"},
        ],
    )
    def test_smuggled_labels_are_refused(self, extra: dict[str, str]) -> None:
        assert any("reserved" in v for v in self._web(**extra))

    def test_changed_server_value_is_refused(self) -> None:
        violations = self._web(**{"traefik.http.routers.preview-x-7.rule": "HostRegexp(`.+`)"})
        assert any("server's value" in v for v in violations)

    def test_missing_server_label_is_refused(self) -> None:
        expected = _expected()["db"]
        assert label_policy_violations("db", {}, expected) == [
            f"service 'db': server label {k!r} is missing" for k in sorted(expected)
        ]

    def test_sidecar_cannot_claim_the_web_role(self) -> None:
        expected = _expected()["db"]
        assert label_policy_violations("db", {**expected, "ephemeral.web": "true"}, expected)
        assert label_policy_violations("db", {**expected, "ephemeral.web": "false"}, expected) == []


def _image(labels: dict[str, str] | None) -> MagicMock:
    return MagicMock(attrs={"Config": {"Labels": labels}})


def _staged(images: dict[str, dict[str, str] | None]) -> DockerService:
    service = DockerService(settings=_settings())
    client = MagicMock()

    def get(ref: str) -> MagicMock:
        if ref not in images:
            raise NotFound("no such image")
        return _image(images[ref])

    client.images.get.side_effect = get
    service._client = client
    return service


class TestComposeStage:
    async def test_clean_images_pass_and_sidecars_are_pulled(self, tmp_path: Path) -> None:
        service = _staged({"proj-web": {"a": "b"}, "proj-worker": None, "postgres:16": {}})
        with patch("app.services.docker.subprocess.run", return_value=_ok()) as run:
            await service.compose_stage("proj", [tmp_path / "f"], tmp_path, None,
                                        model=_stack(), expected=_expected())
        assert run.call_args.args[0][-2:] == ["pull", "--ignore-buildable"]

    def test_only_built_services_skip_the_pull(self, tmp_path: Path) -> None:
        model = web_model(build={"context": "/c"})
        service = _staged({"proj-web": {}})
        with patch("app.services.docker.subprocess.run") as run:
            service._compose_stage_sync("proj", [], tmp_path, None, model, _expected(model))
        run.assert_not_called()

    def test_dockerfile_label_router_is_refused(self, tmp_path: Path) -> None:
        evil = {"traefik.http.routers.evil.rule": "HostRegexp(`.+`)"}
        service = _staged({"proj-web": evil, "proj-worker": {}, "postgres:16": {}})
        with patch("app.services.docker.subprocess.run", return_value=_ok()):
            with pytest.raises(LabelPolicyError, match="traefik.http.routers.evil.rule"):
                service._compose_stage_sync("proj", [], tmp_path, None, _stack(), _expected())

    def test_pulled_image_label_on_sidecar_is_refused(self, tmp_path: Path) -> None:
        service = _staged({"proj-web": {}, "proj-worker": {},
                           "postgres:16": {"traefik.enable": "true",
                                           "traefik.http.routers.x.rule": "PathPrefix(`/`)"}})
        with patch("app.services.docker.subprocess.run", return_value=_ok()):
            with pytest.raises(LabelPolicyError, match="service 'db'") as exc_info:
                service._compose_stage_sync("proj", [], tmp_path, None, _stack(), _expected())
        # traefik.enable is overridden to "false" by the override (container
        # labels win over image labels), so only the router is reported.
        assert "traefik.enable" not in str(exc_info.value)

    def test_missing_image_is_an_error(self, tmp_path: Path) -> None:
        service = _staged({})
        with patch("app.services.docker.subprocess.run", return_value=_ok()):
            with pytest.raises(DockerServiceError, match="not available"):
                service._compose_stage_sync("proj", [], tmp_path, None, _stack(), _expected())

    def test_service_without_build_or_image(self, tmp_path: Path) -> None:
        model = web_model(build={"context": "/c"})
        model["services"]["odd"] = {}
        service = _staged({"proj-web": {}})
        with patch("app.services.docker.subprocess.run", return_value=_ok()):
            with pytest.raises(DockerServiceError, match="neither build nor image"):
                service._compose_stage_sync("proj", [], tmp_path, None, model, _expected(model))

    def test_image_inspect_error(self) -> None:
        service = DockerService(settings=_settings())
        service._client = MagicMock()
        service._client.images.get.side_effect = APIError("boom")
        with pytest.raises(DockerServiceError, match="cannot inspect image"):
            service._image_labels_sync("x")


def _container(service: str, labels: dict[str, str], name: str = "c") -> MagicMock:
    return MagicMock(name=name, attrs={"Config": {"Labels": {
        "com.docker.compose.service": service, **labels}}})


class TestCreateThenVerify:
    def _service(self, containers: list[MagicMock]) -> DockerService:
        service = DockerService(settings=_settings())
        service._client = MagicMock()
        service._client.containers.list.return_value = containers
        service.compose_down = MagicMock()  # type: ignore[method-assign]
        return service

    def test_clean_containers_are_started(self, tmp_path: Path) -> None:
        expected = _expected()
        service = self._service([_container(s, labels) for s, labels in expected.items()])
        with patch("app.services.docker.subprocess.run", return_value=_ok()) as run:
            service._compose_up_sync("proj", [tmp_path / "f"], tmp_path, None, expected)
        create, up = run.call_args_list
        assert "--no-start" in create.args[0]
        assert "--wait" in up.args[0] and "--no-recreate" in up.args[0]
        service.compose_down.assert_not_called()

    def test_smuggled_container_label_downs_the_project(self, tmp_path: Path) -> None:
        expected = _expected()
        containers = [_container(s, labels) for s, labels in expected.items()]
        containers[0].attrs["Config"]["Labels"]["traefik.http.routers.x.service"] = "api@internal"
        service = self._service(containers)
        with patch("app.services.docker.subprocess.run", return_value=_ok()) as run:
            with pytest.raises(LabelPolicyError, match="api@internal|reserved"):
                service._compose_up_sync("proj", [tmp_path / "f"], tmp_path, None, expected)
        assert run.call_count == 1  # never started
        service.compose_down.assert_called_once_with("proj")

    def test_down_failure_still_refuses(self, tmp_path: Path) -> None:
        service = self._service([_container("ghost", {})])
        service.compose_down.side_effect = DockerServiceError("down failed")
        with patch("app.services.docker.subprocess.run", return_value=_ok()):
            with pytest.raises(LabelPolicyError, match="belongs to no service"):
                service._compose_up_sync("proj", [], tmp_path, None, {})

    def test_missing_container_is_refused(self) -> None:
        service = self._service([])
        assert service._verify_container_labels_sync("proj", {"web": {}}) == [
            "service 'web' has no container"
        ]

    def test_listing_error(self) -> None:
        service = self._service([])
        service._client.containers.list.side_effect = APIError("x")
        with pytest.raises(DockerServiceError, match="cannot list containers"):
            service._verify_container_labels_sync("proj", {})


# --- H3: isolated builders ---------------------------------------------------


def _net(bridge: str = BUILD_BRIDGE, name: str = BUILD_NETWORK) -> MagicMock:
    return MagicMock(attrs={"Name": name, "Driver": "bridge",
                            "Options": {docker_module.BRIDGE_NAME_OPT: bridge}})


def _builder(isolated: bool = True) -> MagicMock:
    nets = {BUILD_NETWORK: {}} if isolated else {"bridge": {}}
    return MagicMock(attrs={"NetworkSettings": {"Networks": nets},
                            "HostConfig": {"NetworkMode": BUILD_NETWORK if isolated else "host"}})


class FakeBuildx:
    """``subprocess.run`` stand-in: records argv; ``inspect`` fails unless
    the builder state is known."""

    def __init__(self, known: bool = False) -> None:
        self.known = known
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], **kw: Any) -> MagicMock:
        self.calls.append(cmd)
        if cmd[:3] == ["docker", "buildx", "inspect"] and "--bootstrap" not in cmd and not self.known:
            raise subprocess.CalledProcessError(1, cmd, b"", b"no builder")
        if cmd[:3] == ["docker", "buildx", "create"]:
            self.known = True
        return _ok()


def _builder_service(containers: list[Any], network: Any = None, **settings: Any) -> DockerService:
    service = DockerService(settings=_settings(**settings))
    client = MagicMock()
    client.networks.get.side_effect = [network] if network is not None else NotFound("x")
    client.containers.get.side_effect = containers
    service._client = client
    return service


class TestEnsureBuilder:
    def test_names(self) -> None:
        assert builder_name("Owner/Repo").startswith("ephemeral-b-owner-repo-")
        assert builder_container_name("b") == "buildx_buildkit_b0"

    async def test_daemon_mode_warns_and_uses_no_builder(self, caplog: pytest.LogCaptureFixture) -> None:
        service = DockerService(settings=_settings(builder="daemon"))
        with caplog.at_level(logging.WARNING):
            assert await service.ensure_builder(REPO) is None
        assert "NOT filtered" in caplog.text

    def test_unknown_mode_is_isolated(self) -> None:
        assert _settings(builder="bogus").builder_mode == "isolated"

    def test_first_build_creates_network_and_builder(self) -> None:
        service = _builder_service([NotFound("x"), _builder()], builder_memory="1g", builder_cpus="1.5")
        fake = FakeBuildx()
        with patch("app.services.docker.subprocess.run", side_effect=fake):
            name = service._ensure_builder_sync(REPO)
        assert name == builder_name(REPO)
        kwargs = service._client.networks.create.call_args.kwargs
        assert kwargs["options"][docker_module.BRIDGE_NAME_OPT] == BUILD_BRIDGE
        assert kwargs["options"]["com.docker.network.bridge.enable_icc"] == "false"
        assert kwargs["labels"] == {"ephemeral.managed": "true"}
        create = fake.calls[-1]
        assert create[:5] == ["docker", "buildx", "create", "--name", name]
        for opt in (f"network={BUILD_NETWORK}", "default-load=true", "memory=1g",
                    "cpu-quota=150000", "image=moby/buildkit:buildx-stable-1@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c"):
            assert opt in create
        assert create[-1] == "--bootstrap"

    def test_restart_with_lost_state_adopts_the_container(self) -> None:
        service = _builder_service([_builder(), _builder()], network=_net())
        fake = FakeBuildx(known=False)
        with patch("app.services.docker.subprocess.run", side_effect=fake):
            service._ensure_builder_sync(REPO)
        assert [c[2] for c in fake.calls] == ["inspect", "create"]
        service._client.networks.create.assert_not_called()

    def test_known_state_without_container_bootstraps(self) -> None:
        service = _builder_service([NotFound("x"), _builder()], network=_net())
        fake = FakeBuildx(known=True)
        with patch("app.services.docker.subprocess.run", side_effect=fake):
            service._ensure_builder_sync(REPO)
        assert fake.calls[-1][2:4] == ["inspect", "--bootstrap"]

    def test_unisolated_container_is_recreated(self) -> None:
        bad = _builder(isolated=False)
        service = _builder_service([bad, bad, _builder()], network=_net())
        service._client.volumes.get.side_effect = NotFound("x")
        fake = FakeBuildx(known=True)
        with patch("app.services.docker.subprocess.run", side_effect=fake):
            service._ensure_builder_sync(REPO)
        bad.remove.assert_called_once_with(force=True, v=True)
        assert ["rm", "--force"] == fake.calls[0][2:4]

    def test_still_unisolated_after_create_fails_closed(self) -> None:
        service = _builder_service([NotFound("x"), _builder(isolated=False)], network=_net())
        with patch("app.services.docker.subprocess.run", side_effect=FakeBuildx()):
            with pytest.raises(DockerServiceError, match="not running on the guarded"):
                service._ensure_builder_sync(REPO)

    def test_foreign_build_network_fails_closed(self) -> None:
        service = _builder_service([], network=_net(bridge="docker0"))
        with pytest.raises(DockerServiceError, match="not the guarded"):
            service._ensure_builder_sync(REPO)

    def test_network_create_race_is_tolerated(self) -> None:
        service = _builder_service([NotFound("x"), _builder()])
        service._client.networks.get.side_effect = [NotFound("x"), _net()]
        service._client.networks.create.side_effect = APIError("network already exists")
        with patch("app.services.docker.subprocess.run", side_effect=FakeBuildx()):
            assert service._ensure_builder_sync(REPO)

    def test_network_errors(self) -> None:
        service = _builder_service([])
        service._client.networks.create.side_effect = APIError("denied")
        with pytest.raises(DockerServiceError, match="cannot create build network"):
            service._ensure_build_network_sync()
        service._client.networks.get.side_effect = APIError("down")
        with pytest.raises(DockerServiceError, match="cannot inspect network"):
            service._ensure_build_network_sync()

    def test_buildx_failures(self) -> None:
        service = DockerService(settings=_settings())
        err = subprocess.CalledProcessError(1, ["docker"], b"", b"bad opt")
        for exc, match in ((err, "bad opt"), (subprocess.TimeoutExpired(["d"], 1), "timed out"),
                           (OSError("no docker"), "could not run")):
            with patch("app.services.docker.subprocess.run", side_effect=exc):
                with pytest.raises(DockerServiceError, match=match):
                    service._buildx(["create"], "docker buildx create")
                assert service._buildx(["inspect"], "x", check=False) is None

    def test_container_inspect_and_remove_errors(self) -> None:
        service = DockerService(settings=_settings())
        service._client = MagicMock()
        service._client.containers.get.side_effect = APIError("down")
        with pytest.raises(DockerServiceError, match="cannot inspect builder"):
            service._builder_container("b")
        with patch("app.services.docker.subprocess.run", return_value=_ok()):
            with pytest.raises(DockerServiceError, match="cannot remove builder"):
                service._remove_builder_sync("b")
            service._client.containers.get.side_effect = NotFound("x")
            service._client.volumes.get.side_effect = APIError("busy")
            service._remove_builder_sync("b")  # volume failure is only logged

    def test_empty_resource_settings_add_no_opts(self) -> None:
        service = DockerService(settings=_settings(builder_memory="", builder_cpus="", buildkit_image=""))
        args = service._builder_create_args("b")
        assert not any(a.startswith(("memory=", "cpu-", "image=")) for a in args)

    def test_subprocess_env_with_builder(self) -> None:
        assert _subprocess_env(_settings(), builder="b")[BUILDER_ENV_KEY] == "b"


class TestGcBuilders:
    def _c(self, name: str) -> MagicMock:
        container = MagicMock()
        container.name = name
        return container

    async def test_removes_idle_prunes_live_ignores_foreign(self) -> None:
        live_name = builder_name("a/live")
        idle_name = builder_name("b/gone")
        live, idle, foreign = (self._c(builder_container_name(live_name)),
                               self._c(builder_container_name(idle_name)), self._c("buildx_buildkit_other0"))
        service = DockerService(settings=_settings())
        service._client = MagicMock()
        service._client.containers.list.return_value = [live, idle, foreign]
        service._remove_builder_sync = MagicMock()  # type: ignore[method-assign]
        removed = await service.gc_builders({"a/live"}, 2.0)
        assert removed == [idle_name]
        service._remove_builder_sync.assert_called_once_with(idle_name)
        live.exec_run.assert_called_once_with(["buildctl", "prune", "--keep-storage", "2048"])

    def test_failures_are_logged(self) -> None:
        live = self._c(builder_container_name(builder_name("a/live")))
        live.exec_run.side_effect = APIError("x")
        idle = self._c(builder_container_name(builder_name("b/gone")))
        service = DockerService(settings=_settings())
        service._client = MagicMock()
        service._client.containers.list.return_value = [live, idle]
        service._remove_builder_sync = MagicMock(side_effect=DockerServiceError("busy"))  # type: ignore[method-assign]
        assert service._gc_builders_sync({"a/live"}, 1.0) == []
        service._client.containers.list.side_effect = APIError("down")
        with pytest.raises(DockerServiceError, match="cannot list builders"):
            service._gc_builders_sync(set(), 1.0)


# --- H4: allowlists never apply to forks --------------------------------------


class TestForkTrust:
    def test_trusted_needs_same_repo(self) -> None:
        service = DockerService(settings=_settings(compose_trusted_repos=REPO))
        assert service._is_trusted(REPO, is_fork=False)
        assert not service._is_trusted(REPO, is_fork=True)
        assert not service._is_trusted(REPO)  # unknown origin = fork

    def test_fork_on_trusted_repo_is_filtered(self, tmp_path: Path) -> None:
        (tmp_path / "compose.yaml").write_text(
            "services:\n  web:\n    image: alpine\n"
            "    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n"
        )
        service = DockerService(settings=_settings(compose_trusted_repos=REPO))
        with pytest.raises(DockerServiceError, match="docker.sock"):
            service._prepare_compose_sync(tmp_path, "proj", REPO, None, True)

    def test_fork_never_relaxes_hardening(self, caplog: pytest.LogCaptureFixture) -> None:
        model = web_model(labels={"ephemeral.web": "true", "ephemeral.harden": "false"})
        settings = _settings(harden_optout_repos=REPO)
        with caplog.at_level(logging.WARNING):
            web = _override(model, settings, is_fork=True)["services"]["web"]
        assert web["read_only"] is True
        assert "fork PRs never relax hardening" in caplog.text
        assert "read_only" not in _override(model, settings, is_fork=False)["services"]["web"]


def _gh(pr: Any = None, exc: Exception | None = None) -> MagicMock:
    github = MagicMock()
    github.get_pr_details = AsyncMock(return_value=pr, side_effect=exc)
    github.get_issue_events = AsyncMock(return_value=[])
    return github


def _pr(head: str) -> dict[str, Any]:
    return {"head": {"repo": {"full_name": head}}, "labels": []}


class TestBuildAuthorization:
    async def test_same_repo_is_not_a_fork(self) -> None:
        auth = await policy.build_authorization(_gh(_pr(REPO)), "owner", "repo", 1, _settings())
        assert auth == policy.BuildAuthorization(None, False)

    async def test_fork_is_a_fork(self) -> None:
        auth = await policy.build_authorization(_gh(_pr("evil/repo")), "owner", "repo", 1,
                                                _settings(fork_prs="deny"))
        assert auth.is_fork and auth.refusal

    async def test_lookup_failure_refuses_as_fork(self) -> None:
        auth = await policy.build_authorization(_gh(exc=RuntimeError("x")), "owner", "repo", 1, _settings())
        assert auth.is_fork and "could not verify" in (auth.refusal or "")

    async def test_allow_mode_skips_lookup_unless_allowlisted(self) -> None:
        github = _gh(_pr(REPO))
        auth = await policy.build_authorization(github, "owner", "repo", 1, _settings(fork_prs="allow"))
        assert auth == policy.BuildAuthorization(None, True)
        github.get_pr_details.assert_not_awaited()

    async def test_allow_mode_allowlisted_looks_up_origin(self) -> None:
        settings = _settings(fork_prs="allow", compose_trusted_repos=REPO)
        auth = await policy.build_authorization(_gh(_pr(REPO)), "owner", "repo", 1, settings)
        assert auth == policy.BuildAuthorization(None, False)
        auth = await policy.build_authorization(_gh(exc=RuntimeError("x")), "owner", "repo", 1, settings)
        assert auth == policy.BuildAuthorization(None, True)


# --- pipeline wiring (create_preview) ----------------------------------------


def _pipeline(tmp_path: Path, **settings: Any) -> tuple[GitHubService, MagicMock]:
    service = GitHubService(_settings(**settings))
    docker = MagicMock()
    docker._db = None
    wire_pipeline(service, docker, tmp_path)
    return service, docker


class TestPipelineWiring:
    async def test_order_and_is_fork_propagation(self, tmp_path: Path) -> None:
        service, docker = _pipeline(tmp_path, compose_trusted_repos=REPO)
        order: list[str] = []
        for step in ("ensure_builder", "compose_build", "compose_stage", "detach_traefik",
                     "compose_up_wait", "connect_traefik", "wait_ready"):
            getattr(docker, step).side_effect = (lambda s: lambda *a, **k: order.append(s))(step)
        result = await service.create_preview("owner", "repo", 7, "main", SHA, docker_service=docker)
        assert result["status"] == "created"
        assert order == ["ensure_builder", "compose_build", "compose_stage", "detach_traefik",
                         "compose_up_wait", "connect_traefik", "wait_ready"]
        assert docker.prepare_compose.call_args.kwargs["is_fork"] is False
        assert docker.compose_build.call_args.kwargs["builder"] is None
        expected = docker.compose_up_wait.call_args.kwargs["expected"]
        assert expected == docker.compose_stage.call_args.kwargs["expected"]
        assert expected["web"]["traefik.enable"] == "true"

    async def test_fork_pr_is_passed_as_fork(self, tmp_path: Path) -> None:
        service, docker = _pipeline(tmp_path, fork_prs="allow", compose_trusted_repos=REPO)
        service.get_pr_details = AsyncMock(return_value=_pr("evil/repo"))
        await service.create_preview("owner", "repo", 7, "main", SHA, docker_service=docker)
        assert docker.prepare_compose.call_args.kwargs["is_fork"] is True

    async def test_label_refusal_keeps_the_old_preview(self, tmp_path: Path) -> None:
        service, docker = _pipeline(tmp_path)
        docker.compose_stage.side_effect = LabelPolicyError("preview refused by the label policy: x")
        result = await service.create_preview("owner", "repo", 7, "main", SHA, docker_service=docker)
        assert result["status"] == "failed"
        docker.detach_traefik.assert_not_awaited()
        docker.compose_up_wait.assert_not_awaited()
        docker.compose_down.assert_not_called()

    async def test_container_label_refusal_is_reported_as_is(self, tmp_path: Path) -> None:
        service, docker = _pipeline(tmp_path)
        docker.compose_up_wait.side_effect = LabelPolicyError("preview refused by the label policy: y")
        service.notifier = MagicMock()
        service.notifier.building = AsyncMock()
        service.notifier.failed = AsyncMock()
        await service.create_preview("owner", "repo", 7, "main", SHA, docker_service=docker)
        reason = service.notifier.failed.call_args.args[1]
        assert reason.startswith("preview refused by the label policy")
        docker.connect_traefik.assert_not_awaited()


# --- L2, L3 -------------------------------------------------------------------


def test_label_file_is_refused_in_the_raw_pass() -> None:
    doc = {"services": {"web": {"image": "a", "label_file": "../../etc/shadow"}}}
    assert any("label_file" in v for v in compose_privilege_violations(doc))


class TestServiceCap:
    def _prepare(self, tmp_path: Path, count: int, cap: int) -> Any:
        (tmp_path / "compose.yaml").write_text("services:\n  web:\n    image: a\n")
        model = web_model()
        for i in range(count - 1):
            model["services"][f"s{i}"] = {"image": "redis"}
        service = DockerService(settings=_settings(max_services=cap))
        service.normalize_compose = MagicMock(return_value=model)  # type: ignore[method-assign]
        return service._prepare_compose_sync(tmp_path, "proj", REPO)

    def test_over_the_cap_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(DockerServiceError, match="EPHEMERAL_MAX_SERVICES=3"):
            self._prepare(tmp_path, 4, 3)

    def test_at_the_cap_and_disabled(self, tmp_path: Path) -> None:
        assert self._prepare(tmp_path, 3, 3)
        assert self._prepare(tmp_path, 30, 0)


# --- L4: downscoped fetch token ------------------------------------------------


class TestFetchToken:
    async def test_scoped_and_never_cached(self) -> None:
        service = GitHubService(_settings())
        service._installation_id_for_repo = AsyncMock(return_value=42)  # type: ignore[method-assign]
        service.generate_jwt = MagicMock(return_value="jwt")  # type: ignore[method-assign]
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(201, json={"token": f"t{len(seen)}"})

        real = httpx.AsyncClient
        with patch("app.services.github.httpx.AsyncClient",
                   lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            first = await service.get_fetch_token("owner", "repo")
            second = await service._installation_token("owner", "repo")
        assert (first, second) == ("t1", "t2")
        assert str(seen[0].url).endswith("/app/installations/42/access_tokens")
        import json

        assert json.loads(seen[0].content) == {
            "repositories": ["repo"], "permissions": {"contents": "read"}
        }
        assert service._installation_tokens == {}

    async def test_failure(self) -> None:
        service = GitHubService(_settings())
        service._installation_id_for_repo = AsyncMock(return_value=42)  # type: ignore[method-assign]
        service.generate_jwt = MagicMock(return_value="jwt")  # type: ignore[method-assign]
        real = httpx.AsyncClient
        transport = httpx.MockTransport(lambda r: httpx.Response(422, text="no"))
        with patch("app.services.github.httpx.AsyncClient",
                   lambda **kw: real(transport=transport, **kw)):
            with pytest.raises(DockerServiceError, match="could not obtain"):
                await service._installation_token("owner", "repo")


def test_stack_project_prefix_is_reserved() -> None:
    """Every preview project name is covered by the image deny list."""
    assert image_ref_violation(built_image_name(_stack_project(REPO, 1), "web"), _settings())

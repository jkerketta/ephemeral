"""Network topology contract: explicit proxy network, isolated control net,
one edge network per preview.

HIGH-1 fix: the backend and Postgres live on a separate
``ephemeral-control`` network that preview containers must never join.
W2.1: previews no longer join the shared ``ephemeral-proxy`` network
either (it is for Traefik, the backend and cloudflared only): each
preview's web service sits on its own project ``default`` network and the
backend connects Traefik to it, so previews cannot reach each other.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.services import docker as docker_module

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestBackendNetworkName:
    def test_network_name_targets_explicit_proxy_network(self) -> None:
        """The literal name must match the explicit ``name:`` given to the
        shared network in the root docker-compose.yml and Traefik's
        provider config — Compose would otherwise create a per-project
        prefixed network Traefik can never see."""
        assert docker_module.NETWORK_NAME == "ephemeral-proxy"

    def test_edge_network_is_the_project_default_network(self) -> None:
        assert docker_module.edge_network("ephemeral-pr-7-o-r-abc123") == (
            "ephemeral-pr-7-o-r-abc123_default"
        )

    def test_bridge_ifname_fits_linux_limit_and_guard_prefix(self) -> None:
        """The host egress guard matches ``eph+`` interfaces (IFNAMSIZ 16)."""
        name = docker_module.bridge_ifname("ephemeral-pr-7-o-r-abc123_default")
        assert len(name) == 15 and name.startswith("eph")
        assert name != docker_module.bridge_ifname("ephemeral-pr-8-o-r-abc123_default")


class TestPreviewsNeverJoinSharedNetworks:
    def test_override_references_neither_proxy_nor_control(self) -> None:
        from pipeline_helpers import web_model

        from app.config import Settings

        text = docker_module.render_override(
            web_model("ephemeral-pr-1-o-r-abc123"),
            settings=Settings(github_app_id="1", github_webhook_secret="s"),
            repo_full_name="o/r", pr_number=1, sha="a" * 40,
            preview_id="x", router="preview-o-r-1", hostname="pr-1.example",
        )
        assert docker_module.NETWORK_NAME not in text
        assert docker_module.CONTROL_NETWORK_NAME not in text
        assert '"traefik.docker.network": "ephemeral-pr-1-o-r-abc123_default"' in text


class TestRootComposeTopology:
    @pytest.fixture(autouse=True)
    def _load_compose(self) -> None:
        compose_path = REPO_ROOT / "docker-compose.yml"
        self.compose = yaml.safe_load(compose_path.read_text())

    def _service(self, name: str) -> dict:
        return self.compose["services"][name]

    def _networks_of(self, service: str) -> set[str]:
        return set(self._service(service).get("networks", []))

    def test_proxy_network_has_explicit_literal_name(self) -> None:
        proxy = self.compose["networks"]["ephemeral-proxy"]
        assert proxy.get("name") == "ephemeral-proxy"

    def test_control_network_is_named_and_internal(self) -> None:
        """The backend strips previews from CONTROL_NETWORK_NAME; without an
        explicit name Compose prefixes it and the strip never matches."""
        control = self.compose["networks"]["ephemeral-control"]
        assert control.get("name") == docker_module.CONTROL_NETWORK_NAME
        assert control.get("internal") is True

    def test_db_password_is_configurable_and_consistent(self) -> None:
        db_pw = self._service("db")["environment"]["POSTGRES_PASSWORD"]
        assert "${POSTGRES_PASSWORD" in db_pw
        env = self._service("ephemeral")["environment"]
        url = next(e for e in env if e.startswith("DATABASE_URL="))
        assert "${POSTGRES_PASSWORD" in url

    def test_traefik_does_not_publish_8080(self) -> None:
        assert "8080:8080" not in self._service("traefik")["ports"]

    def test_traefik_sits_only_on_the_proxy_network(self) -> None:
        assert self._networks_of("traefik") == {"ephemeral-proxy"}

    def test_backend_on_proxy_and_control(self) -> None:
        assert self._networks_of("ephemeral") == {
            "ephemeral-proxy",
            "ephemeral-control",
        }

    def test_db_on_control_network_only(self) -> None:
        """Postgres must not be reachable from preview containers."""
        assert self._networks_of("db") == {"ephemeral-control"}


def _traefik_args() -> dict[str, str]:
    """Traefik static config as ``{"--flag": "value"}`` from compose."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    args: dict[str, str] = {}
    for arg in compose["services"]["traefik"]["command"]:
        key, _, value = arg.partition("=")
        args[key.lower()] = value
    return args


class TestTraefikProviderConfig:
    def test_static_config_file_is_gone(self) -> None:
        """Traefik reads one static source: CLI args in compose. A stale
        traefik.yml would silently be ignored (or override the args)."""
        assert not (REPO_ROOT / "traefik" / "traefik.yml").exists()
        compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
        volumes = compose["services"]["traefik"]["volumes"]
        assert not any("traefik.yml" in v for v in volumes)

    def test_provider_filters_on_the_proxy_network(self) -> None:
        args = _traefik_args()
        assert args["--providers.docker.network"] == "ephemeral-proxy"
        assert args["--providers.docker.network"] == docker_module.NETWORK_NAME

    def test_provider_is_opt_in(self) -> None:
        assert _traefik_args()["--providers.docker.exposedbydefault"] == "false"

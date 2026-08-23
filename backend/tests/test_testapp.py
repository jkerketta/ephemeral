"""Regression tests for the compose test app used in manual E2E validation."""

from __future__ import annotations

from pathlib import Path

TESTAPP_DIR = Path(__file__).resolve().parents[2] / "testapp"


class TestTestappCompose:
    """The testapp must not publish host ports: previews are routed via
    Traefik on the shared Docker network, and a fixed host port would
    collide across concurrent previews."""

    def test_web_service_publishes_no_host_ports(self) -> None:
        compose_text = (TESTAPP_DIR / "docker-compose.yml").read_text()

        assert "ports:" not in compose_text
        assert "3000:3000" not in compose_text

    def test_dockerfile_still_exposes_port_3000(self) -> None:
        dockerfile_text = (TESTAPP_DIR / "Dockerfile").read_text()

        assert "EXPOSE 3000" in dockerfile_text

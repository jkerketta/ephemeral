"""Docker container management service stub.

In Phase 2+ this will handle:
- Building preview images from PR branches
- Starting/stopping preview containers
- Managing Traefik labels for dynamic routing
- Cleanup of expired environments
"""

from dataclasses import dataclass


@dataclass
class DockerService:
    """Stub for Docker container operations."""

    docker_host: str = "unix:///var/run/docker.sock"

    async def build_image(self, repository: str, branch: str, commit_sha: str) -> str:
        """Build a Docker image for a preview environment. Stub returns empty string."""
        # Phase 2: Implement with docker-py or HTTP API
        return ""

    async def start_container(
        self,
        image: str,
        container_name: str,
        traefik_labels: dict[str, str],
    ) -> str:
        """Start a preview container with Traefik labels. Stub returns empty string."""
        # Phase 2: Implement with docker-py or HTTP API
        return ""

    async def stop_container(self, container_id: str) -> None:
        """Stop and remove a preview container. Stub is a no-op."""
        # Phase 2: Implement with docker-py or HTTP API
        return

    async def list_preview_containers(self) -> list[dict]:
        """List all active preview containers. Stub returns empty list."""
        # Phase 2: Implement with docker-py or HTTP API
        return []

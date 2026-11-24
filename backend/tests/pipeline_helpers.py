"""Shared wiring for tests that drive ``GitHubService.create_preview``
through a mocked V2 compose pipeline (fetch → prepare → build → up →
probe)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

TOKEN = "ghs_pipelinetoken123"


def web_model(project: str = "proj", **web: Any) -> dict[str, Any]:
    """Minimal normalized compose model with one web service."""
    return {
        "name": project,
        "services": {
            "web": {
                "image": "app",
                "labels": {"ephemeral.web": "true"},
                "networks": {"default": None},
                **web,
            }
        },
        "networks": {"default": {"name": f"{project}_default"}},
    }


def wire_pipeline(
    service: Any,
    docker: Any,
    tmp_path: Path,
    model: dict[str, Any] | None = None,
) -> Any:
    """Replace every pipeline step on ``docker`` with a mock (success)."""
    checkout = tmp_path / "checkout"
    service._get_token_for_repo = AsyncMock(return_value=(TOKEN, 1))
    docker.fetch_pr_head = AsyncMock(return_value=checkout)
    docker.prepare_compose = AsyncMock(
        return_value=(checkout / "compose.yaml", model or web_model())
    )
    docker.compose_build = AsyncMock()
    docker.compose_up_wait = AsyncMock()
    docker.wait_ready = AsyncMock()
    docker._ensure_network = AsyncMock()
    docker.stop_container = AsyncMock()
    docker.compose_down = MagicMock()
    docker.remove_labeled_previews = AsyncMock(return_value=0)
    docker.count_active_previews = AsyncMock(return_value=0)
    return docker

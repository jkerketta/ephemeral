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


async def same_repo_pr(owner: str, repo: str, number: int) -> dict[str, Any]:
    """``get_pr_details`` payload for a non-fork PR."""
    return {"number": number, "head": {"repo": {"full_name": f"{owner}/{repo}"}}}


def wire_pipeline(
    service: Any,
    docker: Any,
    tmp_path: Path,
    model: dict[str, Any] | None = None,
) -> Any:
    """Replace every pipeline step on ``docker`` with a mock (success)."""
    checkout = tmp_path / "checkout"
    service._get_token_for_repo = AsyncMock(return_value=(TOKEN, 1))
    service.get_fetch_token = AsyncMock(return_value=TOKEN)
    # Build-time trust check (W2.4): a same-repo PR unless a test says
    # otherwise.
    service.get_pr_details = AsyncMock(side_effect=same_repo_pr)
    service.get_issue_events = AsyncMock(return_value=[])
    docker.fetch_pr_head = AsyncMock(return_value=checkout)
    docker.prepare_compose = AsyncMock(
        return_value=(checkout / "compose.yaml", model or web_model())
    )
    docker.ensure_builder = AsyncMock(return_value="ephemeral-b-test")
    docker.compose_build = AsyncMock()
    docker.compose_stage = AsyncMock()
    docker.compose_up_wait = AsyncMock()
    docker.wait_ready = AsyncMock()
    docker.detach_traefik = AsyncMock(return_value=[])
    docker.connect_traefik = AsyncMock(return_value=True)
    docker.stop_container = AsyncMock()
    docker.compose_down = MagicMock()
    docker.remove_labeled_previews = AsyncMock(return_value=0)
    docker.count_active_previews = AsyncMock(return_value=0)
    return docker

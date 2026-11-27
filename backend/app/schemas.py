"""Pydantic schemas for request/response validation."""

from datetime import datetime

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Health check response schema."""

    status: str
    version: str
    webhook: str = "configured"
    # Egress guard (W2.2/W2.3): "active" | "inactive" | "unguarded"
    # (inactive while EPHEMERAL_ALLOW_UNGUARDED=true).
    egress_guard: str = "inactive"


class WebhookPayload(BaseModel):
    """GitHub webhook payload schema (simplified)."""

    action: str
    pull_request: dict | None = None
    repository: dict | None = None


class WebhookResponse(BaseModel):
    """Webhook acknowledgement response schema."""

    status: str
    event_type: str | None = None
    message: str


class PreviewEnvironmentResponse(BaseModel):
    """Preview environment response schema."""

    id: str
    pr_number: int
    repository: str
    branch: str
    commit_sha: str
    status: str
    url: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PRCommentRequest(BaseModel):
    """Request to post a comment on a pull request."""

    owner: str
    repo: str
    pr_number: int
    body: str


class PRCommentResponse(BaseModel):
    """Response after posting/updating a PR comment."""

    id: int
    html_url: str
    body: str
    created_at: datetime
    updated_at: datetime


class WebhookEvent(BaseModel):
    """Parsed webhook event with routing information."""

    event_type: str
    action: str | None = None
    repository_full_name: str | None = None
    pr_number: int | None = None
    branch: str | None = None
    commit_sha: str | None = None
    installation_id: int | None = None
    # installation / installation_repositories events only.
    # ``repositories`` is None when the payload carried no list (as
    # opposed to an empty one); for installation_repositories it holds
    # ``repositories_removed``.
    account_login: str | None = None
    repositories: list[str] | None = None
    # pull_request events only (trust policy, plan §1.6). Defaults keep
    # older callers working: a same-repo, non-draft, unlabeled PR.
    draft: bool = False
    # True when the head repo is gone (null) or differs from the base repo.
    is_fork: bool = False
    labels: list[str] = []
    # The label added/removed by a labeled/unlabeled event.
    label: str | None = None
    sender_login: str | None = None

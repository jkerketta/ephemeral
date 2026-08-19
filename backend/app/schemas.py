"""Pydantic schemas for request/response validation."""

from datetime import datetime

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Health check response schema."""

    status: str
    version: str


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

"""GitHub webhook receiver endpoint."""

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from app.schemas import WebhookResponse

router = APIRouter()


@router.post("/webhook", response_model=WebhookResponse)
async def receive_webhook(
    payload: dict,
    x_github_event: str | None = Header(default=None),
) -> JSONResponse:
    """Accept and acknowledge GitHub webhook payloads.

    In Phase 2+ this will validate signatures, parse events,
    and trigger preview environment creation/teardown.
    """
    event_type = x_github_event or "unknown"
    return JSONResponse(
        content=WebhookResponse(
            status="received",
            event_type=event_type,
            message=f"Webhook event '{event_type}' acknowledged.",
        ).model_dump()
    )

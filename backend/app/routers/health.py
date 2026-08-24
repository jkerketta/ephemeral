"""Health check endpoint."""

from fastapi import APIRouter

from app.config import get_settings
from app.schemas import HealthResponse

router = APIRouter()


@router.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Return application health status.

    The process stays healthy even while webhook processing is disabled:
    ``webhook`` reports ``unconfigured`` so operators (and smoke checks)
    can distinguish a running-but-unconfigured deployment from a down one.
    """
    settings = get_settings()
    return HealthResponse(
        status="ok",
        version=settings.app_version,
        webhook=(
            "configured" if settings.secret_configured else "unconfigured"
        ),
    )

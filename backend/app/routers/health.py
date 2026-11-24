"""Health (liveness), readiness, and the internal-only guard."""

import asyncio
import ipaddress

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import get_settings
from app.database import async_session
from app.readiness import is_configured
from app.schemas import HealthResponse
from app.services.docker import DockerService, get_docker_executor

router = APIRouter()

CHECK_TIMEOUT_SECONDS = 2.0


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


def _is_private(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return False  # unparseable -> fail closed
    return addr.is_private or addr.is_loopback


def require_internal(request: Request) -> None:
    """404 unless the request comes from a private/loopback network.

    Traefik exposes the backend router publicly for the webhook host, so
    operational endpoints must not be reachable from the internet. A
    public first ``X-Forwarded-For`` hop (the original client) is refused.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and not _is_private(forwarded.split(",")[0]):
        raise HTTPException(status_code=404)
    client = request.client
    if client is None or not _is_private(client.host):
        raise HTTPException(status_code=404)


def _short(exc: BaseException) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "error: timeout"
    return f"error: {type(exc).__name__}"


async def _check_db() -> str:
    async def _select() -> None:
        async with async_session() as session:
            await session.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_select(), CHECK_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        return _short(exc)
    return "ok"


async def _check_docker() -> str:
    loop = asyncio.get_running_loop()
    try:
        await asyncio.wait_for(
            loop.run_in_executor(
                get_docker_executor(), DockerService()._get_client().ping
            ),
            CHECK_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001
        return _short(exc)
    return "ok"


@router.get("/ready", dependencies=[Depends(require_internal)])
async def ready() -> JSONResponse:
    """Readiness: DB + Docker daemon + webhook configuration."""
    db_status, docker_status = await asyncio.gather(
        _check_db(), _check_docker()
    )
    configured = is_configured()
    body = {
        "status": "ready",
        "db": db_status,
        "docker": docker_status,
        "webhook": "configured" if configured else "error: not configured",
    }
    if db_status != "ok" or docker_status != "ok" or not configured:
        body["status"] = "not ready"
        return JSONResponse(body, status_code=503)
    return JSONResponse(body)

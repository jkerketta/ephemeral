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
from app.services.docker import (
    DockerService,
    egress_guard_label,
    egress_guard_status,
    get_docker_executor,
)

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
    guard = await egress_guard_status(settings)
    return HealthResponse(
        status="ok",
        version=settings.app_version,
        webhook=(
            "configured" if settings.secret_configured else "unconfigured"
        ),
        egress_guard=egress_guard_label(guard, settings),
    )


def _is_private(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return False  # unparseable -> fail closed
    return addr.is_private or addr.is_loopback


# Headers a reverse proxy adds. Their presence means the request was
# relayed (Traefik sets X-Forwarded-*/X-Real-Ip on every request).
_PROXY_HEADERS = ("forwarded", "x-real-ip")
_PROXY_HEADER_PREFIX = "x-forwarded-"


def _proxied(request: Request) -> bool:
    return any(
        name in _PROXY_HEADERS or name.startswith(_PROXY_HEADER_PREFIX)
        for name in (key.lower() for key in request.headers.keys())
    )


def require_internal(request: Request) -> None:
    """404 unless a direct, un-proxied private/loopback client calls.

    Any proxied request is refused: Traefik exposes the backend router
    publicly for the webhook host, and previews can reach Traefik on
    their edge network, where the forwarded client IP is a private
    preview address — so no forwarded hop can be trusted. Operators and
    scrapers call the backend directly (``docker exec ephemeral ...`` or
    ``ephemeral:8000`` on the proxy network), never through Traefik.
    """
    if _proxied(request):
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

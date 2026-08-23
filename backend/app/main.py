"""Ephemeral - PR sandbox orchestrator."""

import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI

from app.config import Settings, get_settings
from app.database import engine, init_db
from app.readiness import is_configured
from app.routers import health, webhook
from app.services.docker import DockerService, shutdown_docker_executor

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan: init DB and validate config on startup.

    Configuration problems are logged CRITICAL here but do not crash the
    process (no crash-loop): /health stays up for orchestration while
    /webhook refuses work with 503 until the configuration validates.
    """
    await init_db()
    is_configured()

    # Best-effort disk hygiene: prune stale ephemeral preview images so
    # per-SHA builds do not accrete forever. Daemon absence is fine here.
    try:
        removed = await DockerService().sweep_stale_images()
        if removed:
            logger.info(
                "Startup sweep removed %d stale preview image(s)", len(removed)
            )
    except Exception:  # noqa: BLE001 - never block boot on housekeeping
        logger.warning("Stale image sweep failed at startup", exc_info=True)

    yield

    await engine.dispose()
    shutdown_docker_executor()


settings = get_settings()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application.

    The interactive API surface (docs/redoc/openapi) is disabled unless
    DEBUG is set: the backend sits behind a tunnel and its only public
    endpoint is the webhook, which needs no schema explorer.
    """
    settings = settings or get_settings()
    expose_docs = settings.debug
    app = FastAPI(
        title="Ephemeral",
        description="Self-hosted PR sandbox orchestrator",
        version=settings.app_version,
        lifespan=lifespan,
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if expose_docs else None,
        openapi_url="/openapi.json" if expose_docs else None,
    )
    app.include_router(health.router)
    app.include_router(webhook.router)
    return app


app = create_app()

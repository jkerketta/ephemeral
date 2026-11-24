"""Ephemeral - PR sandbox orchestrator."""

import asyncio
import json
import logging
import logging.config
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI

from app.config import Settings, get_settings
from app.database import engine, init_db
from app.readiness import is_configured
from app.routers import health, metrics, webhook
from app.services import reconciler, worker
from app.services.docker import DockerService, shutdown_docker_executor



class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg, exc."""

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "ts": self.formatTime(record),
                "level": record.levelname,
                "logger": record.name,
                "msg": record.getMessage(),
                "exc": self.formatException(record.exc_info)
                if record.exc_info
                else None,
            }
        )


def configure_logging(settings: Settings | None = None) -> None:
    """Route the ``app`` logger hierarchy to stderr at LOG_LEVEL."""
    settings = settings or get_settings()
    level = (settings.log_level or "INFO").upper()
    if level not in logging.getLevelNamesMapping():
        level = "INFO"
    formatter = (
        {"()": "app.main.JsonFormatter"}
        if settings.log_format.lower() == "json"
        else {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"}
    )
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"app": formatter},
            "handlers": {
                "app_stderr": {
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stderr",
                    "formatter": "app",
                }
            },
            "loggers": {
                "app": {
                    "level": level,
                    "handlers": ["app_stderr"],
                    "propagate": False,
                }
            },
        }
    )


configure_logging()
logger = logging.getLogger(__name__)

# How long shutdown waits for in-flight builds before cancelling them.
# Compose teardown of a cancelled build is best-effort either way, so a
# bounded drain beats hanging SIGTERM forever.
SHUTDOWN_DRAIN_TIMEOUT_SECONDS = 60.0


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
        removed = await DockerService().sweep_stale_images(
            max_age_days=get_settings().image_retention_days
        )
        if removed:
            logger.info(
                "Startup sweep removed %d stale preview image(s)", len(removed)
            )
    except Exception:  # noqa: BLE001 - never block boot on housekeeping
        logger.warning("Stale image sweep failed at startup", exc_info=True)

    if get_settings().run_background_loops:
        await worker.start()
        await reconciler.start()

    yield

    await reconciler.stop(timeout=SHUTDOWN_DRAIN_TIMEOUT_SECONDS)
    await worker.stop(timeout=SHUTDOWN_DRAIN_TIMEOUT_SECONDS)

    # Drain in-flight background builds before tearing down the engine:
    # disposing under live sessions orphans half-built stacks and loses
    # commit statuses/comments. Done-but-unreaped tasks (their loop may
    # be gone) are skipped — only live work needs draining.
    background = {t for t in webhook._background_tasks if not t.done()}
    if background:
        logger.info(
            "Shutdown: waiting up to %.0fs for %d in-flight webhook "
            "task(s)",
            SHUTDOWN_DRAIN_TIMEOUT_SECONDS,
            len(background),
        )
        _done, pending = await asyncio.wait(
            background, timeout=SHUTDOWN_DRAIN_TIMEOUT_SECONDS
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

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
    app.include_router(metrics.router)
    app.include_router(webhook.router)
    return app


app = create_app()

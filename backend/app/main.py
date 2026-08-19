"""Ephemeral - PR sandbox orchestrator."""

from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI

from app.config import get_settings
from app.database import init_db
from app.routers import health, webhook


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan: init DB on startup."""
    await init_db()
    yield


settings = get_settings()

app = FastAPI(
    title="Ephemeral",
    description="Self-hosted PR sandbox orchestrator",
    version=settings.app_version,
    lifespan=lifespan,
)

app.include_router(health.router)
app.include_router(webhook.router)

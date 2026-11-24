"""Prometheus ``/metrics`` endpoint (plan C4).

Internal-only (private client networks; see ``require_internal``) and
toggled by ``EPHEMERAL_METRICS`` (default enabled; ``0``/``false``/``off``
disables it with a 404).
"""

import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import func, select

from app import metrics
from app.database import async_session
from app.models import Job, PreviewEnvironment
from app.routers.health import require_internal

logger = logging.getLogger(__name__)

router = APIRouter()


def metrics_enabled() -> bool:
    return os.environ.get("EPHEMERAL_METRICS", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


async def _refresh_gauges() -> None:
    """Best-effort refresh of DB-derived gauges; never raises."""
    try:
        async with async_session() as session:
            active = await session.scalar(
                select(func.count())
                .select_from(PreviewEnvironment)
                .where(PreviewEnvironment.status.in_(("building", "running")))
            )
            pending = await session.scalar(
                select(func.count()).select_from(Job).where(Job.status == "pending")
            )
        metrics.ACTIVE_PREVIEWS.set(active or 0)
        metrics.JOBS_PENDING.set(pending or 0)
    except Exception:  # noqa: BLE001
        logger.warning("Could not refresh DB gauges for /metrics", exc_info=True)


@router.get("/metrics", dependencies=[Depends(require_internal)])
async def metrics_endpoint() -> Response:
    if not metrics_enabled():
        raise HTTPException(status_code=404)
    await _refresh_gauges()
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

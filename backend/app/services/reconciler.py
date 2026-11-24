"""Background reconciler loop (plan Phase C). Stub: filled in by its task.

Lifespan contract (app.main): `await start()` after init_db returns
immediately (spawn tasks internally); `await stop()` on shutdown must
finish or cancel in-flight work within the drain timeout.
"""

from __future__ import annotations


async def start() -> None:
    return None


async def stop(timeout: float = 60.0) -> None:
    return None

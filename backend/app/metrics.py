"""Prometheus metrics shared across the backend (plan C4).

Producers import and update these; ``/metrics`` (routers/metrics.py)
exposes the default registry. Gauges that mirror DB state (active
previews, pending jobs) are refreshed at scrape time by the endpoint.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

BUILDS = Counter(
    "ephemeral_builds_total",
    "Preview build attempts by result",
    ["result"],  # ready | failed | superseded | refused
)
BUILD_SECONDS = Histogram(
    "ephemeral_build_seconds",
    "Wall time from building to ready/failed",
    buckets=(10, 30, 60, 120, 300, 600, 900, 1800),
)
TEARDOWNS = Counter(
    "ephemeral_teardowns_total",
    "Preview teardowns by reason (job reason: closed, draft, unlabeled, "
    "installation, ttl, orphan, admin; unknown when a job carries none)",
    ["reason"],
)
JOBS = Counter(
    "ephemeral_jobs_total", "Jobs processed by kind and outcome", ["kind", "outcome"]
)
ACTIVE_PREVIEWS = Gauge(
    "ephemeral_active_previews", "Preview rows in building/running state"
)
JOBS_PENDING = Gauge("ephemeral_jobs_pending", "Jobs waiting to run")
RECONCILE_ACTIONS = Counter(
    "ephemeral_reconcile_actions_total", "Reconciler actions", ["action"]
)

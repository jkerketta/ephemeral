"""Startup validation of required GitHub configuration.

Misconfiguration must not crash-loop the service: the process boots with
a healthy ``/health`` so operators can read the CRITICAL log lines and
fix the environment, while ``/webhook`` refuses work with 503 until the
configuration validates.
"""

from __future__ import annotations

import logging
from pathlib import Path

from cryptography.hazmat.primitives.serialization import (
    load_pem_private_key,
)

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_validated: bool = False
_last_logged_problems: tuple[str, ...] = ()


def reset_validation() -> None:
    """Clear cached validation state (used by tests)."""
    global _validated, _last_logged_problems  # noqa: PLW0603
    _validated = False
    _last_logged_problems = ()


def find_config_problems(settings: Settings | None = None) -> list[str]:
    """Return human-readable problems with the required GitHub config."""
    settings = settings or get_settings()
    problems: list[str] = []

    if not settings.github_app_id.strip():
        problems.append("GITHUB_APP_ID is not set")
    if not settings.github_webhook_secret.strip():
        problems.append("GITHUB_WEBHOOK_SECRET is not set")

    key_path = Path(settings.github_app_private_key_path)
    if not key_path.is_file():
        problems.append(f"private key not found at {key_path}")
    else:
        try:
            load_pem_private_key(key_path.read_bytes(), password=None)
        except Exception as exc:  # noqa: BLE001 - any parse failure counts
            problems.append(
                f"private key at {key_path} is not a valid PEM key: {exc}"
            )
    return problems


def is_configured(settings: Settings | None = None) -> bool:
    """Validate GitHub configuration, logging CRITICAL when broken.

    A successful check is cached for the lifetime of the process;
    failures are re-evaluated on each call so a fixed configuration is
    picked up without a restart where possible.
    """
    global _validated, _last_logged_problems  # noqa: PLW0603
    if _validated:
        return True

    problems = find_config_problems(settings)
    if problems:
        # Log the full problem set once per distinct set: while
        # unconfigured every webhook re-checks, and re-emitting N
        # CRITICAL lines per request would flood operator logs.
        problem_set = tuple(problems)
        if problem_set != _last_logged_problems:
            for problem in problems:
                logger.critical(
                    "GitHub configuration invalid: %s "
                    "(webhook processing disabled until fixed)",
                    problem,
                )
            _last_logged_problems = problem_set
        return False

    logger.info("GitHub configuration validated")
    _validated = True
    return True

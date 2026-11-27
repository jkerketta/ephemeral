"""Shared test fixtures."""

from __future__ import annotations

from typing import Generator
from unittest.mock import MagicMock

import pytest


def _generate_pem() -> str:
    """Generate a valid RSA private key in PEM form."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(
        public_exponent=65537, key_size=2048
    )
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


@pytest.fixture(scope="session")
def _session_pem_path(tmp_path_factory: pytest.TempPathFactory) -> str:
    """One valid PEM key shared by the whole test session."""
    key_file = tmp_path_factory.mktemp("keys") / "session-key.pem"
    key_file.write_text(_generate_pem())
    return str(key_file)


@pytest.fixture(autouse=True)
def _set_test_env(
    monkeypatch: pytest.MonkeyPatch, _session_pem_path: str
) -> Generator[None, None, None]:
    """Set required environment variables for tests."""
    from app import readiness
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("GITHUB_APP_ID", "12345")
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "Iv1.test123")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "test-secret-for-hmac")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", _session_pem_path)
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///test.db")
    # Worker/reconciler loops stay off unless a test opts in.
    monkeypatch.setenv("EPHEMERAL_RUN_BACKGROUND_LOOPS", "false")
    # Disk guard off by default: the test host's free space must never
    # refuse pipeline tests (test_caps_and_disk_guard.py opts back in).
    monkeypatch.setenv("EPHEMERAL_MIN_FREE_GB", "0")
    readiness.reset_validation()
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def rsa_key_pair() -> tuple[str, str]:
    """Generate an RSA key pair for testing."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return private_pem, public_pem


@pytest.fixture
def write_test_private_key(rsa_key_pair: tuple[str, str], tmp_path: MagicMock) -> str:
    """Write a test RSA private key to a temp file and return its path."""
    key_path = tmp_path / "test-key.pem"
    key_path.write_text(rsa_key_pair[0])
    return str(key_path)


@pytest.fixture(autouse=True)
def _app_logs_reach_caplog() -> Generator[None, None, None]:
    """``app`` logger has propagate=False in production (no double logs);
    caplog hooks the root logger, so re-enable propagation per test."""
    import logging

    app_logger = logging.getLogger("app")
    previous = app_logger.propagate
    app_logger.propagate = True
    yield
    app_logger.propagate = previous


@pytest.fixture(autouse=True)
def _default_notifier_is_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests must never reach api.github.com.

    GitHubService defaults to StickyNotifier, whose HTTP calls bypass the
    service-level mocks most tests use. Swap the default for the
    LegacyNotifier (which routes through the mockable GitHubService API
    methods); tests/test_sticky_notifier.py builds StickyNotifier directly.
    """
    from app.services import github as github_module
    from app.services.notify import LegacyNotifier

    monkeypatch.setattr(github_module, "StickyNotifier", LegacyNotifier)


@pytest.fixture(autouse=True)
def _egress_guard_active_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[None, None, None]:
    """Unit tests must never probe the real Docker daemon for the egress
    guard (W2.3): it reports active unless a test patches
    ``app.services.docker.inspect_egress_guard`` itself. The probe cache
    is cleared around every test."""
    from app.services import docker as docker_module

    docker_module.reset_guard_cache()
    monkeypatch.setattr(
        docker_module,
        "inspect_egress_guard",
        lambda settings: docker_module.GuardStatus(True, "test default"),
    )
    yield
    docker_module.reset_guard_cache()

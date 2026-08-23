"""Shared test fixtures."""

from __future__ import annotations

import os
from typing import Generator
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def _set_test_env(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Set required environment variables for tests."""
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("GITHUB_APP_ID", "12345")
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "Iv1.test123")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "test-secret-for-hmac")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", "/tmp/test-key.pem")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///test.db")
    get_settings.cache_clear()
    yield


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

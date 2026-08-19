"""Tests for configuration loading."""

from __future__ import annotations

import pytest

from app.config import Settings


class TestSettings:
    """Tests for Settings configuration."""

    def test_default_values(self) -> None:
        """Settings should have sensible defaults."""
        settings = Settings(
            database_url="sqlite+aiosqlite:///test.db",
            github_app_id="123",
        )
        assert settings.app_version == "0.1.0"
        assert settings.app_host == "0.0.0.0"
        assert settings.app_port == 8000
        assert settings.github_api_base_url == "https://api.github.com"

    def test_github_settings_loaded(self) -> None:
        """GitHub settings should be configurable."""
        settings = Settings(
            database_url="sqlite+aiosqlite:///test.db",
            github_app_id="999",
            github_app_client_id="Iv1.abc",
            github_webhook_secret="secret123",
            github_api_base_url="https://github.example.com/api/v3",
        )
        assert settings.github_app_id == "999"
        assert settings.github_app_client_id == "Iv1.abc"
        assert settings.github_webhook_secret == "secret123"
        assert settings.github_api_base_url == "https://github.example.com/api/v3"

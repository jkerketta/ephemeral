"""Tests for configuration loading."""

from __future__ import annotations

import pytest

from app import __version__
from app.config import Settings


class TestSettings:
    """Tests for Settings configuration."""

    def test_app_version_cannot_be_overridden(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W3.1: the version comes only from app.__version__; a stale
        APP_VERSION in the environment must not change what /health says."""
        monkeypatch.setenv("APP_VERSION", "9.9.9")
        settings = Settings(database_url="sqlite+aiosqlite:///test.db")
        assert settings.app_version == __version__

    def test_default_values(self) -> None:
        """Settings should have sensible defaults."""
        settings = Settings(
            database_url="sqlite+aiosqlite:///test.db",
            github_app_id="123",
        )
        assert settings.app_version == __version__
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

    def test_secret_configured_true_when_set(self) -> None:
        settings = Settings(
            database_url="sqlite+aiosqlite:///test.db",
            github_webhook_secret="secret123",
        )
        assert settings.secret_configured is True

    def test_secret_configured_false_when_blank(self) -> None:
        settings = Settings(
            database_url="sqlite+aiosqlite:///test.db",
            github_webhook_secret="",
        )
        assert settings.secret_configured is False

    def test_secret_configured_false_when_whitespace_only(self) -> None:
        """A whitespace-only secret is no secret: HMAC keys of spaces are
        as public as the empty string."""
        settings = Settings(
            database_url="sqlite+aiosqlite:///test.db",
            github_webhook_secret="   ",
        )
        assert settings.secret_configured is False


class TestRepoAllowlists:
    """CRITICAL-2 proportionate fix: server-side allowlists."""

    def test_allowlist_settings_default_empty(self) -> None:
        settings = Settings(database_url="sqlite+aiosqlite:///test.db")
        assert settings.harden_optout_repos == ""
        assert settings.compose_trusted_repos == ""
        assert settings.harden_optout_repos_set == frozenset()
        assert settings.compose_trusted_repos_set == frozenset()

    def test_hardening_optout_loaded_from_prefixed_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "EPHEMERAL_HARDEN_OPTOUT_REPOS", "owner/trusted-repo"
        )
        settings = Settings(database_url="sqlite+aiosqlite:///test.db")
        assert settings.harden_optout_repos_set == {"owner/trusted-repo"}

    def test_compose_trusted_loaded_from_prefixed_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "EPHEMERAL_COMPOSE_TRUSTED_REPOS",
            "owner/one, owner/two ,owner/three",
        )
        settings = Settings(database_url="sqlite+aiosqlite:///test.db")
        assert settings.compose_trusted_repos_set == {
            "owner/one",
            "owner/two",
            "owner/three",
        }

    def test_repo_lists_ignore_blanks(self) -> None:
        settings = Settings(
            database_url="sqlite+aiosqlite:///test.db",
            harden_optout_repos="owner/a,, owner/b",
        )
        assert settings.harden_optout_repos_set == {"owner/a", "owner/b"}


def test_stale_app_version_in_env_file_is_ignored(tmp_path):
    """A pre-0.1.0 .env with APP_VERSION must not stop the backend."""
    from app import __version__
    from app.config import Settings

    env = tmp_path / ".env"
    env.write_text("APP_VERSION=1.0.0\nSOME_COMPOSE_ONLY_KEY=x\n")
    settings = Settings(_env_file=str(env))
    assert settings.app_version == __version__

"""Tests for DEBUG-gated behavior: SQL echo and API docs exposure."""

from __future__ import annotations

import pytest

from app.config import Settings


class TestDebugFlag:
    def test_debug_defaults_to_false(self) -> None:
        assert Settings().debug is False

    def test_debug_reads_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DEBUG", "true")
        assert Settings().debug is True

    def test_engine_echo_is_off_by_default(self) -> None:
        """SQL echo must not spill statements (with bound repo/branch/URL
        values) into production logs."""
        from app.database import engine

        assert engine.echo is False


class TestDocsGating:
    """FastAPI's interactive docs must not be publicly exposed."""

    def test_docs_disabled_in_production(self) -> None:
        from app.main import create_app

        app = create_app(Settings(debug=False))
        assert app.docs_url is None
        assert app.redoc_url is None
        assert app.openapi_url is None

    def test_docs_enabled_in_debug(self) -> None:
        from app.main import create_app

        app = create_app(Settings(debug=True))
        assert app.docs_url == "/docs"
        assert app.redoc_url == "/redoc"
        assert app.openapi_url == "/openapi.json"

    def test_default_app_has_no_docs(self) -> None:
        from app.main import app as default_app

        assert default_app.docs_url is None

"""Tests for DEBUG-gated behavior: SQL echo and API docs exposure."""

from __future__ import annotations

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

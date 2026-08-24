"""Fail-closed configuration gates in the installer CLI.

CRITICAL-1 follow-up: ``ephemeral start`` must refuse to bring the stack
up while GITHUB_WEBHOOK_SECRET is blank — a running-but-unconfigured
orchestrator accepts forged webhooks.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest


def _load_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Import installer/ephemeral-cli.py as a module, isolated per test."""
    repo_root = Path(__file__).resolve().parents[2]
    cli_path = repo_root / "installer" / "ephemeral-cli.py"
    spec = importlib.util.spec_from_file_location(
        f"ephemeral_cli_under_test_{id(tmp_path)}", cli_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # Point the module at a throwaway checkout so the real ~/.ephemeral
    # .env can never leak into assertions.
    monkeypatch.setattr(module, "REPO_DIR", tmp_path)
    monkeypatch.setattr(module, "ENV_FILE", tmp_path / ".env")
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    # The daemon gate is orthogonal to the secret gate under test and
    # would otherwise exit first on hosts without a running daemon.
    monkeypatch.setattr(module, "require_docker_running", lambda: None)
    # Health polling must not actually run during unit tests.
    monkeypatch.setattr(module, "wait_for_health", lambda deadline: True)
    return module


def _write_env(tmp_path: Path, secret: str) -> None:
    (tmp_path / ".env").write_text(
        f"GITHUB_APP_ID=12345\nGITHUB_WEBHOOK_SECRET={secret}\n"
    )


class TestWebhookSecretGate:
    def test_start_refuses_blank_secret(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        _write_env(tmp_path, "")
        compose_calls: list[tuple] = []
        monkeypatch.setattr(
            cli, "run_compose", lambda *a, **k: compose_calls.append(a)
        )

        with pytest.raises(SystemExit):
            _call_start(cli)

        assert not compose_calls, "must refuse before any compose command"

    def test_start_refuses_whitespace_secret(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        _write_env(tmp_path, "   ")
        monkeypatch.setattr(cli, "run_compose", lambda *a, **k: None)

        with pytest.raises(SystemExit):
            _call_start(cli)

    def test_start_proceeds_when_secret_set(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        _write_env(tmp_path, "real-secret")
        started: list[tuple] = []
        monkeypatch.setattr(
            cli, "run_compose", lambda *a, **k: started.append(a)
        )
        monkeypatch.setattr(
            cli, "wait_for_health", lambda deadline: True
        )

        _call_start(cli)

        assert started, "compose up must run once the secret is configured"

    def test_error_message_names_the_exact_fix(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        _write_env(tmp_path, "")
        monkeypatch.setattr(cli, "run_compose", lambda *a, **k: None)

        with pytest.raises(SystemExit):
            _call_start(cli)

        out = capsys.readouterr().err + capsys.readouterr().out
        assert "GITHUB_WEBHOOK_SECRET" in out
        assert str(tmp_path / ".env") in out


def _call_start(cli: ModuleType) -> None:
    import argparse

    cli.cmd_start(argparse.Namespace())

"""Fail-closed configuration gates in the installer CLI.

CRITICAL-1 follow-up: ``ephemeral start`` must refuse to bring the stack
up while GITHUB_WEBHOOK_SECRET is blank — a running-but-unconfigured
orchestrator accepts forged webhooks.
"""

from __future__ import annotations

import importlib.util
import subprocess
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
    # Point the module at a throwaway checkout so the real install's
    # .env can never leak into assertions.
    monkeypatch.setattr(module, "REPO_DIR", tmp_path)
    monkeypatch.setattr(module, "ENV_FILE", tmp_path / ".env")
    for var in (
        "GITHUB_WEBHOOK_SECRET",
        "EPHEMERAL_INGRESS",
        "CLOUDFLARE_TUNNEL_TOKEN",
        "ACME_EMAIL",
        "EPHEMERAL_TUNNEL_HOST",
    ):
        monkeypatch.delenv(var, raising=False)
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
        started = _recording_compose(cli, monkeypatch)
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


# ---------------------------------------------------------------------------
# Ingress gates and compose profiles (B3)
# ---------------------------------------------------------------------------


def _write_ingress_env(tmp_path: Path, **values: str) -> None:
    lines = ["GITHUB_APP_ID=12345", "GITHUB_WEBHOOK_SECRET=real-secret"]
    lines += [f"{key}={value}" for key, value in values.items()]
    (tmp_path / ".env").write_text("\n".join(lines) + "\n")


def _recording_compose(
    cli: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> list[tuple]:
    calls: list[tuple] = []

    def record(*args: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(cli, "run_compose", record)
    return calls


# Release mode (no docker-compose.dev.yml in the throwaway checkout) pulls
# every image before `up`.
PULL = ("pull", "--ignore-buildable")


class TestIngressGates:
    @pytest.mark.parametrize(
        ("env", "needle"),
        [
            ({"EPHEMERAL_INGRESS": "cloudflare-tunnel"}, "CLOUDFLARE_TUNNEL_TOKEN"),
            (
                {"EPHEMERAL_INGRESS": "cloudflare-tunnel", "CLOUDFLARE_TUNNEL_TOKEN": " "},
                "CLOUDFLARE_TUNNEL_TOKEN",
            ),
            ({"EPHEMERAL_INGRESS": "acme"}, "ACME_EMAIL"),
            ({"EPHEMERAL_INGRESS": "ngrok"}, "EPHEMERAL_INGRESS"),
            ({"EPHEMERAL_TUNNEL_HOST": "evil`) || Host(`x"}, "backtick"),
        ],
    )
    def test_start_refuses(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        env: dict[str, str],
        needle: str,
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        _write_ingress_env(tmp_path, **env)
        calls = _recording_compose(cli, monkeypatch)

        with pytest.raises(SystemExit):
            _call_start(cli)

        assert not calls, "must refuse before any compose command"
        assert needle in capsys.readouterr().err

    def test_process_env_wins_over_dotenv(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        _write_ingress_env(tmp_path, EPHEMERAL_INGRESS="acme")
        monkeypatch.setenv("ACME_EMAIL", "ops@example.com")
        calls = _recording_compose(cli, monkeypatch)

        _call_start(cli)

        assert calls == [PULL, ("up", "-d")]

    def test_local_start_has_no_profile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        _write_ingress_env(tmp_path, EPHEMERAL_TUNNEL_HOST="hooks.example.com")
        calls = _recording_compose(cli, monkeypatch)

        _call_start(cli)

        assert calls == [PULL, ("up", "-d")]

    def test_cloudflare_adds_profile_everywhere(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import argparse

        cli = _load_cli(tmp_path, monkeypatch)
        _write_ingress_env(
            tmp_path,
            EPHEMERAL_INGRESS="Cloudflare-Tunnel",
            CLOUDFLARE_TUNNEL_TOKEN="tok",
        )
        calls = _recording_compose(cli, monkeypatch)

        cli.cmd_start(argparse.Namespace(build=True))
        cli.cmd_stop(argparse.Namespace())
        cli.cmd_logs(argparse.Namespace(service="cloudflared"))

        profile = ("--profile", "cloudflare")
        assert calls == [
            (*profile, *PULL),
            (*profile, "up", "-d", "--build"),
            (*profile, "down"),
            (*profile, "logs", "--follow", "--tail=100", "cloudflared"),
        ]

    def test_build_flag_parses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        _write_ingress_env(tmp_path)
        calls = _recording_compose(cli, monkeypatch)

        assert cli.main(["start", "--build"]) == 0
        assert calls == [PULL, ("up", "-d", "--build")]


class TestComposeFiles:
    def test_override_file_is_included_when_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cli = _load_cli(tmp_path, monkeypatch)
        base = ["-f", str(cli.COMPOSE_FILE)]
        assert cli.compose_file_args() == base

        override = tmp_path / "docker-compose.override.yml"
        override.write_text("services: {}\n")
        assert cli.compose_file_args() == [*base, "-f", str(override)]

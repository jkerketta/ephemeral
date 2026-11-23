#!/usr/bin/env python3
"""Ephemeral CLI.

Manage the self-hosted Ephemeral stack (backend, database, Traefik) with
docker compose and inspect the preview environments it orchestrates.

Usage:
    ephemeral start [--build] Start the Ephemeral stack and wait until healthy.
    ephemeral stop           Stop the stack (volumes are preserved).
    ephemeral status         Show container states, health, and preview count.
    ephemeral logs [SERVICE] Follow compose logs (optionally for one service).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPO_DIR / "docker-compose.yml"
# Optional operator overrides (e.g. ACME DNS-01, docs/INGRESS.md). Passing
# -f explicitly disables compose's own override auto-discovery, so the CLI
# adds it back when present.
OVERRIDE_FILE_NAME = "docker-compose.override.yml"
ENV_FILE = REPO_DIR / ".env"
HEALTH_TIMEOUT_SECONDS = 90
PREVIEW_LABEL = "ephemeral.preview=true"
INGRESS_MODES = ("local", "cloudflare-tunnel", "acme")
CLOUDFLARE_PROFILE = "cloudflare"


class Ansi:
    """Minimal ANSI styling helpers (no external dependencies)."""

    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    CYAN = "\033[36m"

    @classmethod
    def enabled(cls) -> bool:
        return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None

    @classmethod
    def paint(cls, code: str, text: str) -> str:
        if not cls.enabled():
            return text
        return f"{code}{text}{cls.RESET}"


def info(message: str) -> None:
    print(f"{Ansi.paint(Ansi.CYAN, '==>')} {message}")


def ok(message: str) -> None:
    print(f"{Ansi.paint(Ansi.GREEN, '✔')} {message}")


def warn(message: str) -> None:
    print(f"{Ansi.paint(Ansi.YELLOW, '⚠')} {message}")


def fail(message: str, exit_code: int = 1) -> None:
    print(f"{Ansi.paint(Ansi.RED, '✖')} {message}", file=sys.stderr)
    raise SystemExit(exit_code)


def run_compose(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a docker compose command inside the repository directory."""
    if not COMPOSE_FILE.exists():
        fail(f"docker-compose.yml not found at {COMPOSE_FILE}. Is the repo intact?")
    cmd = ["docker", "compose", *compose_file_args(), *args]
    try:
        result = subprocess.run(cmd, cwd=str(REPO_DIR), check=check)
    except FileNotFoundError:
        fail("docker not found on PATH. Install Docker Desktop or the Docker engine.")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode)
    return result


def compose_file_args() -> list[str]:
    """``-f`` flags: the stack file plus the operator override, if any."""
    files = ["-f", str(COMPOSE_FILE)]
    override = REPO_DIR / OVERRIDE_FILE_NAME
    if override.exists():
        files += ["-f", str(override)]
    return files


def capture(*cmd: str) -> tuple[int, str]:
    """Run a command, returning (returncode, stdout). Never raises on failure."""
    try:
        proc = subprocess.run(
            list(cmd), capture_output=True, text=True, timeout=30, check=False
        )
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""
    return proc.returncode, proc.stdout.strip()


def read_env_file() -> dict[str, str]:
    """Parse KEY=VALUE pairs from the repository .env file, if present."""
    values: dict[str, str] = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        values[key.strip()] = val.strip()
    return values


def effective_env(key: str, default: str = "") -> str:
    """Process environment first, then .env (how docker compose resolves)."""
    from_env = os.environ.get(key)
    if from_env is not None:
        return from_env.strip()
    return read_env_file().get(key, default).strip()


def traefik_domain() -> str:
    return read_env_file().get("TRAEFIK_DOMAIN", "ephemeral.local")


def ingress_mode() -> str:
    """Configured EPHEMERAL_INGRESS, lowercased ('local' when unset)."""
    return (effective_env("EPHEMERAL_INGRESS") or "local").lower()


def compose_profile_args() -> list[str]:
    """Extra compose flags for the configured ingress (cloudflared)."""
    if ingress_mode() == "cloudflare-tunnel":
        return ["--profile", CLOUDFLARE_PROFILE]
    return []


def check_backend_health(timeout_seconds: int = 5) -> bool:
    """GET /health through Traefik using the configured Host header."""
    request = urllib.request.Request(
        "http://127.0.0.1/health", headers={"Host": traefik_domain()}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def wait_for_health(deadline_seconds: int) -> bool:
    info("Waiting for the backend to report healthy...")
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        if check_backend_health():
            return True
        time.sleep(2)
    return False


def require_docker_running() -> None:
    code, _ = capture("docker", "info", "--format", "{{.ServerVersion}}")
    if code != 0:
        fail(
            "Docker daemon is not reachable. Start Docker Desktop (macOS) "
            "or run 'sudo systemctl start docker' (Linux), then retry."
        )


def effective_webhook_secret() -> str:
    """Return the effective GITHUB_WEBHOOK_SECRET ('' when unconfigured).

    The process environment wins over the .env file, mirroring how
    docker compose resolves variables.
    """
    from_env = os.environ.get("GITHUB_WEBHOOK_SECRET")
    if from_env is not None:
        return from_env.strip()
    return read_env_file().get("GITHUB_WEBHOOK_SECRET", "").strip()


def require_webhook_secret() -> None:
    """Refuse to start while the webhook secret is blank (fail-closed).

    An empty secret makes HMAC signatures forgeable by anyone who can
    reach /webhook — the orchestrator would then build and run
    attacker-chosen code on this host.
    """
    if effective_webhook_secret():
        return
    fail(
        "GITHUB_WEBHOOK_SECRET is not set; refusing to start. Without it, "
        "anyone can forge GitHub webhooks and execute code on this host.\n"
        "  Fix: set GITHUB_WEBHOOK_SECRET=<a long random string> in "
        f"{ENV_FILE}, then re-run 'ephemeral start'."
    )


def require_ingress_config() -> None:
    """Refuse to start with an ingress setup that cannot work.

    Each of these fails silently at runtime otherwise: cloudflared
    crash-loops without a token, ACME never issues without an email, and
    a backtick in EPHEMERAL_TUNNEL_HOST breaks the backend router rule so
    Traefik drops it (every webhook then 404s).
    """
    mode = ingress_mode()
    if mode not in INGRESS_MODES:
        fail(
            f"EPHEMERAL_INGRESS={mode!r} is not one of {', '.join(INGRESS_MODES)}; "
            f"refusing to start.\n  Fix: set it in {ENV_FILE} (see docs/INGRESS.md)."
        )
    if mode == "cloudflare-tunnel" and not effective_env("CLOUDFLARE_TUNNEL_TOKEN"):
        fail(
            "EPHEMERAL_INGRESS=cloudflare-tunnel but CLOUDFLARE_TUNNEL_TOKEN is "
            "not set; refusing to start.\n  Fix: create a tunnel in the "
            "Cloudflare dashboard and set CLOUDFLARE_TUNNEL_TOKEN in "
            f"{ENV_FILE} (see docs/INGRESS.md)."
        )
    if mode == "acme" and not effective_env("ACME_EMAIL"):
        fail(
            "EPHEMERAL_INGRESS=acme but ACME_EMAIL is not set; refusing to "
            f"start.\n  Fix: set ACME_EMAIL=<you@example.com> in {ENV_FILE}."
        )
    if "`" in effective_env("EPHEMERAL_TUNNEL_HOST"):
        fail(
            "EPHEMERAL_TUNNEL_HOST contains a backtick, which breaks the "
            "Traefik router rule; refusing to start.\n  Fix: set it to a bare "
            f"hostname (e.g. ephemeral.example.com) in {ENV_FILE}."
        )


def cmd_start(args: argparse.Namespace) -> None:
    require_docker_running()
    require_webhook_secret()
    require_ingress_config()
    mode = ingress_mode()
    services = "traefik, ephemeral, db"
    if mode == "cloudflare-tunnel":
        services += ", cloudflared"
    info(f"Starting the Ephemeral stack ({services}; ingress={mode})...")
    up_args = ["up", "-d"]
    if getattr(args, "build", False):
        up_args.append("--build")
    run_compose(*compose_profile_args(), *up_args)
    if wait_for_health(HEALTH_TIMEOUT_SECONDS):
        ok(f"Ephemeral is up and healthy (http://{traefik_domain()}).")
        if mode == "local":
            warn(
                "Reminder: with EPHEMERAL_INGRESS=local, preview hostnames "
                "resolve only via /etc/hosts or a wildcard DNS name such as "
                "127.0.0.1.sslip.io (see docs/INGRESS.md)."
            )
    else:
        fail(
            f"Backend did not become healthy within {HEALTH_TIMEOUT_SECONDS}s. "
            "Run 'ephemeral logs' to inspect what went wrong."
        )


def cmd_stop(_args: argparse.Namespace) -> None:
    require_docker_running()
    info("Stopping the Ephemeral stack (volumes are kept)...")
    run_compose(*compose_profile_args(), "down")
    ok("Stack stopped. Data volumes were preserved.")


def cmd_status(_args: argparse.Namespace) -> None:
    print(Ansi.paint(Ansi.BOLD, "Ephemeral status"))
    print()

    info("Containers")
    code, output = capture(
        "docker",
        "compose",
        *compose_file_args(),
        "ps",
        "--format",
        "table {{.Name}}\t{{.Service}}\t{{.Status}}",
    )
    if code == 0 and output:
        print(output)
    elif code == 0:
        warn("Stack is not running. Start it with 'ephemeral start'.")
    else:
        warn("Could not query compose (is Docker running?).")
    print()

    if check_backend_health():
        ok("Backend health: healthy (/health returned 200)")
    else:
        warn("Backend health: unreachable (start the stack or check logs)")
    print()

    info("Preview environments")
    code, output = capture(
        "docker",
        "ps",
        "--filter",
        f"label={PREVIEW_LABEL}",
        "--format",
        "{{.Names}}\t{{.Status}}\t{{.Image}}",
    )
    if code != 0:
        warn("Could not list preview containers (is Docker running?).")
        return
    rows = [line for line in output.splitlines() if line]
    print(f"{len(rows)} active preview environment(s)")
    for row in rows:
        name, status, image = (row.split("\t") + ["?"])[:3]
        print(f"  - {name} {Ansi.paint(Ansi.DIM, f'({status}, {image})')}")
    if not rows:
        print(Ansi.paint(Ansi.DIM, "  No preview containers are running right now."))


def cmd_logs(args: argparse.Namespace) -> None:
    require_docker_running()
    service = args.service
    known = {"traefik", "ephemeral", "db", "cloudflared"}
    if service is not None and service not in known:
        warn(f"'{service}' is not a known service ({', '.join(sorted(known))}); passing it to compose anyway.")
    args_list = ["logs", "--follow", "--tail=100"]
    if service is not None:
        args_list.append(service)
    run_compose(*compose_profile_args(), *args_list)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ephemeral",
        description="Manage the self-hosted Ephemeral PR preview orchestrator.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    start_parser = subparsers.add_parser("start", help="Start the Ephemeral stack and wait for health")
    start_parser.add_argument(
        "--build",
        action="store_true",
        help="Rebuild images before starting (docker compose up -d --build)",
    )
    start_parser.set_defaults(func=cmd_start)

    stop_parser = subparsers.add_parser("stop", help="Stop the Ephemeral stack (keeps volumes)")
    stop_parser.set_defaults(func=cmd_stop)

    status_parser = subparsers.add_parser("status", help="Show container states, health, and preview count")
    status_parser.set_defaults(func=cmd_status)

    logs_parser = subparsers.add_parser("logs", help="Follow compose logs, optionally for one service")
    logs_parser.add_argument("service", nargs="?", default=None, help="traefik | ephemeral | db | cloudflared")
    logs_parser.set_defaults(func=cmd_logs)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())

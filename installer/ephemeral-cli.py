#!/usr/bin/env python3
"""Ephemeral CLI.

Manage the self-hosted Ephemeral stack (backend, egress guard, database,
Traefik) with
docker compose and inspect the preview environments it orchestrates.

Usage:
    ephemeral init [--org ORG] [--port N]  Create the GitHub App (manifest
                                 flow) and write .env.
    ephemeral start [--build]    Pull (release) or build (dev) the images, start
                                 the stack and wait until healthy.
    ephemeral stop [--purge]     Stop the stack (volumes are preserved); --purge
                                 also removes the egress guard's firewall rules.
    ephemeral status             Show container states, health, and preview count.
    ephemeral logs [SERVICE]     Follow compose logs (optionally for one service).
    ephemeral logs --preview OWNER/REPO N   Follow one preview's compose logs.
    ephemeral previews [--json]  List previews (from the backend database).
    ephemeral destroy OWNER/REPO N   Enqueue a preview teardown.
    ephemeral rebuild OWNER/REPO N   Enqueue a rebuild at the recorded commit.
    ephemeral jobs [--json] [--limit N]  Recent queue jobs.
    ephemeral reconcile          Run one reconciler pass now.
    ephemeral update [--to vX.Y.Z] [--pre]  Move to a release tag, pull, restart.
    ephemeral doctor [--json] [--with-preview]  Smoke check plus host checks.
    ephemeral preflight [--only host|ports] [--warn-only]  Host requirement checks.
    ephemeral install-command    Print the canonical install command.
    ephemeral --version          Print the version of this checkout.

Which compose files are used (dev vs release mode): see COMPOSE_FILES_HELP,
also printed at the end of `ephemeral --help`.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import html
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

REPO_DIR = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPO_DIR / "docker-compose.yml"
# Optional operator overrides (e.g. ACME DNS-01, docs/INGRESS.md). Passing
# -f explicitly disables compose's own override auto-discovery, so the CLI
# adds it back when present.
OVERRIDE_FILE_NAME = "docker-compose.override.yml"
# Development override: `build: ./backend` instead of the published image.
DEV_COMPOSE_FILE_NAME = "docker-compose.dev.yml"
# Single version source, parsed (never imported: the CLI is stdlib-only).
VERSION_FILE_PARTS = ("backend", "app", "__init__.py")
DEFAULT_IMAGE = "ghcr.io/jkerketta/ephemeral-backend"
# W3.4: the one documented install command; install.sh's header and its
# fallback message carry the same string (tests/test_versioning.py).
INSTALL_COMMAND_TEMPLATE = (
    "git clone --branch v{version} https://github.com/jkerketta/ephemeral"
    " && cd ephemeral && ./installer/install.sh"
)
# Per-checkout state (one-time warning markers). The directory ignores
# itself through its own .gitignore, so it never dirties the work tree.
STATE_DIR_NAME = ".state"
COMPOSE_FILES_HELP = """\
Compose files:
  Every compose call uses docker-compose.yml, then docker-compose.dev.yml in
  dev mode, then docker-compose.override.yml when it exists (operator
  overrides win).

  Dev mode builds the backend image from this checkout instead of pulling
  ghcr.io/jkerketta/ephemeral-backend:<EPHEMERAL_VERSION>. The rule:
    EPHEMERAL_DEV=1|true|yes (process env first, then .env)   dev mode
    EPHEMERAL_DEV=0|false|no                                  release mode
    unset: dev mode exactly when HEAD is not a release tag (vX.Y.Z[-pre]);
           a directory that is not a git checkout uses release mode.
  Dev mode also needs docker-compose.dev.yml to exist.

  'ephemeral start' pulls every image first in release mode, so a local tag
  never shadows the registry image (a failed pull only continues, with a
  warning, when every image is already on the host); in dev mode it
  builds the backend instead.
"""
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


def run_compose(
    *args: str, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a docker compose command inside the repository directory.

    ``env`` adds variables on top of the process environment; they win
    over .env in compose interpolation.
    """
    if not COMPOSE_FILE.exists():
        fail(f"docker-compose.yml not found at {COMPOSE_FILE}. Is the repo intact?")
    cmd = ["docker", "compose", *compose_file_args(), *args]
    kwargs: dict[str, Any] = {"cwd": str(REPO_DIR), "check": check}
    if env:
        kwargs["env"] = {**os.environ, **env}
    try:
        result = subprocess.run(cmd, **kwargs)
    except FileNotFoundError:
        fail("docker not found on PATH. Install Docker Desktop or the Docker engine.")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode)
    return result


def compose_file_args() -> list[str]:
    """``-f`` flags: stack file, dev override in dev mode, operator override."""
    files = ["-f", str(COMPOSE_FILE)]
    if dev_mode()[0]:
        files += ["-f", str(REPO_DIR / DEV_COMPOSE_FILE_NAME)]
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
    return proc.returncode, (proc.stdout or "").strip()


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


# --- version, release tags and dev mode ------------------------------------

_VERSION_LINE_RE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.M)
RELEASE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def read_version(repo_dir: Path | None = None) -> str | None:
    """``__version__`` from backend/app/__init__.py of the checkout."""
    path = (repo_dir or REPO_DIR).joinpath(*VERSION_FILE_PARTS)
    try:
        match = _VERSION_LINE_RE.search(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    return match.group(1) if match else None


def install_command(version: str | None = None) -> str:
    """The canonical install command (W3.4) for this checkout's version."""
    return INSTALL_COMMAND_TEMPLATE.format(version=version or read_version() or "0.0.0")


def semver_key(tag: str) -> tuple[Any, ...]:
    """Sort key with semver precedence (a release outranks its prereleases)."""
    match = RELEASE_TAG_RE.match(tag)
    if not match:
        raise ValueError(f"not a release tag: {tag!r}")
    major, minor, patch, pre = match.groups()
    core = (int(major), int(minor), int(patch))
    if pre is None:
        return (*core, 1, ())
    parts = tuple(
        (0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")
    )
    return (*core, 0, parts)


def is_prerelease(tag: str) -> bool:
    match = RELEASE_TAG_RE.match(tag)
    return bool(match and match.group(4))


def normalize_tag(value: str) -> str:
    tag = value.strip()
    return tag if tag.startswith("v") else f"v{tag}"


def select_release_tag(
    tags: list[str], *, to: str | None = None, pre: bool = False
) -> str:
    """The update target: ``to`` when given, else the highest release
    (prereleases only with ``pre``). Raises ValueError with the reason."""
    releases = [t for t in tags if RELEASE_TAG_RE.match(t)]
    if to:
        wanted = normalize_tag(to)
        if not RELEASE_TAG_RE.match(wanted):
            raise ValueError(f"{to!r} is not a release version (expected vX.Y.Z[-pre])")
        if wanted not in releases:
            known = ", ".join(sorted(releases, key=semver_key)[-5:]) or "none"
            raise ValueError(f"release {wanted} not found (latest tags: {known})")
        return wanted
    candidates = [t for t in releases if pre or not is_prerelease(t)]
    if not candidates:
        raise ValueError(
            "no release tags (vX.Y.Z) found"
            + ("" if pre else "; prereleases are skipped without --pre")
        )
    return max(candidates, key=semver_key)


def head_release_tag() -> str | None:
    """Highest release tag pointing at HEAD, or None (also when git fails)."""
    code, out = capture("git", "-C", str(REPO_DIR), "tag", "--points-at", "HEAD")
    if code != 0:
        return None
    tags = [t.strip() for t in out.splitlines() if RELEASE_TAG_RE.match(t.strip())]
    return max(tags, key=semver_key) if tags else None


def dev_mode() -> tuple[bool, str]:
    """(dev mode?, reason), following COMPOSE_FILES_HELP."""
    if not (REPO_DIR / DEV_COMPOSE_FILE_NAME).exists():
        return False, f"{DEV_COMPOSE_FILE_NAME} is missing"
    raw = effective_env("EPHEMERAL_DEV").lower()
    if raw in _TRUTHY:
        return True, f"EPHEMERAL_DEV={raw}"
    if raw in _FALSY:
        return False, f"EPHEMERAL_DEV={raw}"
    if not (REPO_DIR / ".git").exists():
        return False, "not a git checkout"
    tag = head_release_tag()
    if tag:
        return False, f"checkout is on release tag {tag}"
    return True, "checkout is not on a release tag"


def backend_image() -> str:
    """Backend image reference compose resolves in release mode."""
    image = effective_env("EPHEMERAL_IMAGE") or DEFAULT_IMAGE
    version = effective_env("EPHEMERAL_VERSION") or read_version() or "?"
    return f"{image}:{version}"


def describe_backend_source() -> None:
    """Say where the backend image comes from; flag a stale pinned version."""
    dev, reason = dev_mode()
    if dev:
        info(f"Dev mode ({reason}): the backend image is built from this checkout.")
        return
    info(f"Backend image: {backend_image()} ({reason}).")
    pinned = effective_env("EPHEMERAL_VERSION")
    checkout = read_version()
    if pinned and checkout and pinned != checkout:
        warn(
            f"EPHEMERAL_VERSION={pinned} but this checkout is {checkout}; the stack "
            f"runs image {pinned}.\n  Fix: run 'ephemeral update --to v{checkout}', "
            f"or remove EPHEMERAL_VERSION from {ENV_FILE}."
        )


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


def stack_images() -> list[str]:
    """Image references the stack's compose files resolve to ([] on error)."""
    code, out = capture(
        "docker", "compose", *compose_file_args(), *compose_profile_args(),
        "config", "--images",
    )
    if code != 0:
        return []
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


def missing_local_images(images: list[str]) -> list[str]:
    return [ref for ref in images if capture("docker", "image", "inspect", ref)[0] != 0]


def pull_release_images() -> None:
    """Release mode: refresh every image from its registry before ``up``.

    A tag planted locally (``docker tag evil ghcr.io/...:0.1.0``) would
    otherwise be used as is, because ``up`` only pulls missing images.
    A failed pull is fatal unless every image is already present, in
    which case the local copies are used with a warning.
    """
    info("Pulling the release images (a local tag never shadows the registry)...")
    result = run_compose(*compose_profile_args(), "pull", "--ignore-buildable", check=False)
    if result.returncode == 0:
        return
    images = stack_images()
    missing = missing_local_images(images) if images else ["(could not list the images)"]
    if not missing:
        warn(
            "Could not pull the images from their registries; starting with the "
            "copies already on this host, which were NOT re-checked against the "
            "registry.\n  Fix: check network/registry access, then re-run 'ephemeral start'."
        )
        return
    fail(
        "Pulling the release images failed and these are not on this host: "
        f"{', '.join(missing)}.\n  Fix: check network access to the registries "
        "(and that the GHCR package is public), then re-run 'ephemeral start'. "
        "To run a locally built backend instead, use dev mode (EPHEMERAL_DEV=1)."
    )


def cmd_start(args: argparse.Namespace) -> None:
    require_docker_running()
    require_webhook_secret()
    require_ingress_config()
    mode = ingress_mode()
    services = "traefik, ephemeral, egress-guard, db"
    if mode == "cloudflare-tunnel":
        services += ", cloudflared"
    describe_backend_source()
    up_args = ["up", "-d"]
    if dev_mode()[0]:
        # Dev mode builds the backend from this checkout instead of pulling.
        up_args.append("--build")
    else:
        pull_release_images()
        if getattr(args, "build", False):
            up_args.append("--build")
    info(f"Starting the Ephemeral stack ({services}; ingress={mode})...")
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


GUARD_SERVICE = "egress-guard"
GUARD_SCRIPT = "/app/guard/egress-guard.sh"


def purge_egress_guard() -> bool:
    """Remove the egress guard's host firewall rules; True on success.

    Runs the guard image's ``purge`` in a one-off container (host network,
    NET_ADMIN, from the compose service definition), so it needs no
    iptables on the host. Call it with the guard stopped (a running guard
    re-installs the rules) and before ``down``.
    """
    info("Removing the egress guard's host firewall rules...")
    result = run_compose(
        *compose_profile_args(),
        "run", "--rm", "--no-deps", "-T", GUARD_SERVICE, GUARD_SCRIPT, "purge",
        check=False,
    )
    if result.returncode != 0:
        return False
    ok("Egress guard rules removed.")
    return True


def cmd_stop(args: argparse.Namespace) -> None:
    require_docker_running()
    purge = getattr(args, "purge", False)
    purged = True
    if purge:
        # Stop the guard first (a running guard re-installs the rules),
        # then purge while the compose project still exists: a one-off
        # `compose run` after `down` is unreliable.
        run_compose(*compose_profile_args(), "stop", GUARD_SERVICE)
        purged = purge_egress_guard()
    info("Stopping the Ephemeral stack (volumes are kept)...")
    run_compose(*compose_profile_args(), "down")
    ok("Stack stopped. Data volumes were preserved.")
    if not purge:
        print(
            "  The egress guard's firewall rules stay in place (fail-safe); "
            "'ephemeral stop --purge' removes them."
        )
    elif not purged:
        fail(
            "Could not remove the egress guard's firewall rules. They stay in "
            "place, blocking preview networks only.\n  Fix: re-run 'ephemeral "
            "stop --purge', or delete the EPHEMERAL-FWD/EPHEMERAL-IN chains "
            "from the mangle table by hand."
        )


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
    if getattr(args, "preview", None):
        repo, number = args.preview
        project = preview_project(repo, parse_pr_number(number))
        info(f"Following logs for compose project {project}")
        run_preview_logs(project)
        return
    service = args.service
    known = {"traefik", "ephemeral", GUARD_SERVICE, "db", "cloudflared"}
    if service is not None and service not in known:
        warn(f"'{service}' is not a known service ({', '.join(sorted(known))}); passing it to compose anyway.")
    args_list = ["logs", "--follow", "--tail=100"]
    if service is not None:
        args_list.append(service)
    run_compose(*compose_profile_args(), *args_list)


# --- admin passthrough (python -m app.admin inside the backend) -----------


def run_admin(*admin_args: str) -> None:
    """Run ``python -m app.admin`` in the running backend container.

    The exit code passes through (run_compose raises SystemExit on failure).
    """
    require_docker_running()
    run_compose(
        *compose_profile_args(),
        "exec",
        "-T",
        "ephemeral",
        "python",
        "-m",
        "app.admin",
        *admin_args,
    )


def cmd_previews(args: argparse.Namespace) -> None:
    run_admin("previews", *(["--json"] if args.json else []))


def cmd_destroy(args: argparse.Namespace) -> None:
    run_admin("destroy", args.repo, args.number)


def cmd_rebuild(args: argparse.Namespace) -> None:
    run_admin("rebuild", args.repo, args.number)


def cmd_jobs(args: argparse.Namespace) -> None:
    extra = ["--json"] if args.json else []
    if args.limit is not None:
        extra += ["--limit", str(args.limit)]
    run_admin("jobs", *extra)


def cmd_reconcile(_args: argparse.Namespace) -> None:
    run_admin("reconcile")


# --- preview naming (must match backend/app/services/github.py) ----------

_SLUG_INVALID_RE = re.compile(r"[^a-z0-9-]")
_SLUG_DASHES_RE = re.compile(r"-+")
_SCOPE_PART_MAX = 20


def _slug(value: str) -> str:
    lowered = _SLUG_INVALID_RE.sub("-", value.lower())
    return _SLUG_DASHES_RE.sub("-", lowered).strip("-")


def _scope_part(value: str, fallback: str) -> str:
    part = _slug(value)[:_SCOPE_PART_MAX].strip("-")
    return part or fallback


def preview_scope(full_repo: str) -> str:
    """Reimplementation of the backend's ``preview_scope``.

    The CLI imports nothing from the backend; tests/test_cli_commands.py
    keeps the two in lockstep.
    """
    owner, _, repo = full_repo.partition("/")
    digest = hashlib.sha1(  # noqa: S324 - naming hash, not security
        full_repo.lower().encode("utf-8")
    ).hexdigest()[:6]
    return f"{_scope_part(owner, 'o')}-{_scope_part(repo, 'r')}-{digest}"


def preview_project(full_repo: str, pr_number: int) -> str:
    """Compose project of a preview (``ephemeral-pr-<n>-<scope>``)."""
    if "/" not in full_repo:
        fail(f"invalid repository {full_repo!r} (expected owner/repo)")
    return f"ephemeral-pr-{pr_number}-{preview_scope(full_repo)}"


def parse_pr_number(raw: str) -> int:
    try:
        number = int(raw)
    except ValueError:
        number = 0
    if number <= 0:
        fail(f"invalid PR number {raw!r}")
    return number


def run_preview_logs(project: str) -> None:
    """Follow a preview project's logs.

    Runs from a neutral directory so compose does not load the stack's
    docker-compose.yml: with only ``-p`` it addresses the project by label.
    """
    cmd = ["docker", "compose", "-p", project, "logs", "--follow", "--tail=100"]
    try:
        subprocess.run(cmd, cwd=tempfile.gettempdir(), check=True)
    except FileNotFoundError:
        fail("docker not found on PATH. Install Docker Desktop or the Docker engine.")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode)


# --- update / doctor ------------------------------------------------------


def run_git(*args: str, what: str, fix: str) -> None:
    """Run a git command in the checkout (output to the terminal); fail on error."""
    try:
        subprocess.run(["git", "-C", str(REPO_DIR), *args], check=True)
    except FileNotFoundError:
        fail("git not found on PATH. Fix: install git (sudo apt-get install -y git).")
    except subprocess.CalledProcessError as exc:
        fail(f"{what} failed.\n  Fix: {fix}", exc.returncode or 1)


def git_output(*args: str) -> tuple[int, str]:
    return capture("git", "-C", str(REPO_DIR), *args)


def _checkout(ref: str) -> None:
    run_git(
        "-c", "advice.detachedHead=false", "checkout", "--quiet", ref,
        what=f"git checkout {ref}",
        fix=f"inspect the checkout with 'git -C {REPO_DIR} status'.",
    )


def _restore_checkout(branch: str, head: str) -> str:
    """Return the checkout to where the update started; returns a label."""
    target = branch or head
    try:
        subprocess.run(
            ["git", "-C", str(REPO_DIR), "-c", "advice.detachedHead=false",
             "checkout", "--quiet", target],
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return f"could NOT restore the checkout; run 'git -C {REPO_DIR} checkout {target}'"
    return f"restored the checkout to {branch or head[:12]}"


def cmd_update(args: argparse.Namespace) -> None:
    """Move the checkout to a release tag, fetch its images, restart (W3.6).

    Steps: refuse a dirty tree, fetch tags, pick the target, check it out
    (detached), pull the images (dev mode: build them), and only then write
    EPHEMERAL_VERSION to .env and recreate the stack. A failed pull/build
    restores the previous checkout, leaving the running stack untouched.
    Migrations run when the new backend starts.
    """
    require_docker_running()
    require_webhook_secret()
    require_ingress_config()
    if not (REPO_DIR / ".git").exists():
        fail(
            f"{REPO_DIR} is not a git checkout, so it cannot move between releases.\n"
            f"  Fix: reinstall with: {install_command()}"
        )
    code, dirty = git_output("status", "--porcelain", "--untracked-files=no")
    if code != 0:
        fail(f"git status failed in {REPO_DIR}.\n  Fix: check that it is an intact checkout.")
    if dirty:
        fail(
            "The checkout has local changes to tracked files; refusing to update.\n"
            f"  Fix: commit, stash or discard them (git -C {REPO_DIR} status), "
            "then re-run 'ephemeral update'."
        )
    info("Fetching release tags...")
    # --prune-tags drops local tags the remote no longer has, so a stale or
    # rewritten tag can never be picked as "latest".
    run_git(
        "fetch", "--tags", "--force", "--prune", "--prune-tags",
        what="git fetch --tags",
        fix=f"check network access and 'git -C {REPO_DIR} remote -v'.",
    )
    _, tag_list = git_output("tag", "--list", "v*")
    try:
        target = select_release_tag(tag_list.split(), to=args.to, pre=args.pre)
    except ValueError as exc:
        fail(f"Cannot pick a release: {exc}.\n  Fix: pass --to vX.Y.Z (or --pre for prereleases).")
    target_version = target[1:]
    current = read_version()
    current_tag = f"v{current}" if current and RELEASE_TAG_RE.match(f"v{current}") else None
    if current_tag and not args.to and semver_key(target) < semver_key(current_tag):
        ok(
            f"This checkout ({current}) is newer than the latest "
            f"{'release' if not args.pre else 'tag'} {target}; nothing to do. "
            "Use --pre to include prereleases or --to to pick a version."
        )
        return
    if current_tag and args.to and semver_key(target) < semver_key(current_tag):
        warn(
            f"Downgrading from {current} to {target_version}: database migrations are "
            "not reversed, so the older backend may refuse to start if newer "
            "migrations already ran."
        )
    _, prev_head = git_output("rev-parse", "HEAD")
    _, prev_branch = git_output("symbolic-ref", "--short", "-q", "HEAD")

    if head_release_tag() == target:
        info(f"Already on {target}; re-fetching images and restarting.")
    else:
        info(f"Checking out {target} (was {prev_branch or current or prev_head[:12]})...")
        _checkout(target)
    if prev_branch:
        info(f"Left branch {prev_branch}; return to it with 'git -C {REPO_DIR} checkout {prev_branch}'.")

    env = {"EPHEMERAL_VERSION": target_version}
    dev, reason = dev_mode()
    try:
        if dev:
            info(f"Dev mode ({reason}): rebuilding the backend from this checkout instead of pulling.")
            run_compose(*compose_profile_args(), "build", env=env)
        else:
            info(f"Pulling images for {target}...")
            run_compose(*compose_profile_args(), "pull", env=env)
    except SystemExit:
        restored = _restore_checkout(prev_branch, prev_head)
        fail(
            f"{'Building' if dev else 'Pulling'} the {target} images failed; {restored}. "
            "The running stack is unchanged.\n  Fix: check network/registry access "
            "(or the build output), then re-run 'ephemeral update'."
        )
    upsert_env(ENV_FILE, {"EPHEMERAL_VERSION": target_version})
    info("Restarting the stack (migrations run on backend start)...")
    run_compose(*compose_profile_args(), "up", "-d", env=env)
    if wait_for_health(HEALTH_TIMEOUT_SECONDS):
        ok(f"Ephemeral updated to {target} and healthy.")
    else:
        back = f" Roll back with 'ephemeral update --to {current_tag}'." if current_tag else ""
        fail(
            f"Backend did not become healthy within {HEALTH_TIMEOUT_SECONDS}s "
            f"after updating to {target}. Run 'ephemeral logs ephemeral' to "
            f"investigate.{back}"
        )


# --- host preflight (installer W3.5 / W2.8, reused by doctor) --------------

MIN_DOCKER_VERSION = (24, 0, 0)
MIN_COMPOSE_VERSION = (2, 24, 0)  # `!reset` / `!override` merge tags
MIN_FREE_GB = 20
INGRESS_PORTS = (80, 443)
HOST_WARNING_MARKER = "dedicated-host-warning-shown"
_VERSION_NUM_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


@dataclass
class CheckResult:
    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str
    fix: str = ""


def parse_version_tuple(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_NUM_RE.search(text or "")
    if not match:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def _fmt_version(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


def docker_info() -> dict[str, str] | None:
    """ServerVersion / OperatingSystem / DockerRootDir, or None if unreachable."""
    code, out = capture(
        "docker", "info", "--format",
        "{{.ServerVersion}}|{{.OperatingSystem}}|{{.DockerRootDir}}",
    )
    if code != 0 or "|" not in out:
        return None
    server, os_name, root = (out.split("|") + ["", ""])[:3]
    return {"server_version": server, "operating_system": os_name, "root_dir": root}


def check_platform(
    system: str, machine: str, release: str = "", docker_os: str = ""
) -> CheckResult:
    arch = machine.lower()
    labels = []
    if system != "Linux":
        labels.append(system or "unknown OS")
    elif "microsoft" in release.lower():
        labels.append("Windows (WSL)")
    if arch not in ("x86_64", "amd64"):
        labels.append(arch or "unknown arch")
    if "docker desktop" in docker_os.lower() and system == "Linux":
        labels.append("Docker Desktop")
    if not labels:
        return CheckResult("platform", "ok", f"Linux {arch}")
    return CheckResult(
        "platform",
        "warn",
        f"{' / '.join(labels)} is best effort: only Linux x86_64 is supported, "
        "and preview network isolation is not guaranteed here",
        "use a dedicated Linux x86_64 VM for real use, and never build untrusted "
        "(fork) PRs on this host",
    )


def check_docker_version(info_: dict[str, str] | None) -> CheckResult:
    fix = "upgrade Docker Engine: https://docs.docker.com/engine/install/ (curl -fsSL https://get.docker.com | sh)"
    if info_ is None:
        return CheckResult(
            "docker", "fail", "the Docker daemon is not reachable",
            "start it (sudo systemctl start docker, or launch Docker Desktop) and "
            "make sure your user may use it (sudo usermod -aG docker \"$USER\")",
        )
    version = parse_version_tuple(info_["server_version"])
    if version is None:
        return CheckResult("docker", "fail", f"unrecognized Docker version {info_['server_version']!r}", fix)
    if version < MIN_DOCKER_VERSION:
        return CheckResult(
            "docker", "fail",
            f"Docker {_fmt_version(version)} is too old (need >= {_fmt_version(MIN_DOCKER_VERSION[:2])})",
            fix,
        )
    return CheckResult("docker", "ok", f"Docker {_fmt_version(version)}")


def check_compose_version() -> CheckResult:
    fix = (
        "install a current Compose v2 plugin (sudo apt-get install docker-compose-plugin, "
        "or https://docs.docker.com/compose/install/linux/)"
    )
    code, out = capture("docker", "compose", "version", "--short")
    version = parse_version_tuple(out) if code == 0 else None
    if version is None:
        return CheckResult("compose", "fail", "'docker compose' (Compose v2) is not available", fix)
    if version < MIN_COMPOSE_VERSION:
        return CheckResult(
            "compose", "fail",
            f"Compose {_fmt_version(version)} is too old (need >= "
            f"{_fmt_version(MIN_COMPOSE_VERSION[:2])} for the !reset merge tag)",
            fix,
        )
    return CheckResult("compose", "ok", f"Compose {_fmt_version(version)}")


def check_disk(root_dir: str) -> CheckResult:
    """Free space on the Docker root (falls back to / when it is not on this
    host's filesystem, e.g. inside Docker Desktop's VM)."""
    path = root_dir if root_dir and os.path.isdir(root_dir) else "/"
    try:
        free_gb = shutil.disk_usage(path).free / 1024**3
    except OSError:
        return CheckResult("disk", "fail", f"cannot read free space on {path}", "check that the path exists")
    if free_gb < MIN_FREE_GB:
        return CheckResult(
            "disk", "fail",
            f"only {free_gb:.1f} GB free on {path} (need >= {MIN_FREE_GB} GB for images and builds)",
            "free space (docker system prune -a removes unused images) or grow the disk",
        )
    return CheckResult("disk", "ok", f"{free_gb:.0f} GB free on {path}")


def stack_project_name() -> str:
    """Compose project name of the stack (COMPOSE_PROJECT_NAME or dir name)."""
    explicit = effective_env("COMPOSE_PROJECT_NAME")
    if explicit:
        return explicit.lower()
    name = re.sub(r"[^a-z0-9_-]", "", REPO_DIR.name.lower()).lstrip("_-")
    return name or "ephemeral"


def _is_ephemeral_container(project: str, managed: str, preview: str) -> bool:
    return (
        project == stack_project_name()
        or project.startswith("ephemeral-")
        or managed == "true"
        or preview == "true"
    )


def port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def check_ports(ingress: str) -> CheckResult:
    """80/443 must be free (or already Ephemeral's Traefik). Hard failure
    only for acme, where Traefik must own both publicly; in the other
    modes Traefik still publishes them on the host, so warn."""
    busy: list[str] = []
    ours: list[str] = []
    for port in INGRESS_PORTS:
        code, out = capture(
            "docker", "ps", "--filter", f"publish={port}", "--format",
            '{{.Names}}|{{.Label "com.docker.compose.project"}}',
        )
        holders = [line.split("|") for line in out.splitlines() if line] if code == 0 else []
        if any(len(h) > 1 and h[1] == stack_project_name() for h in holders):
            ours.append(str(port))
        elif holders:
            busy.append(f"{port} (container {holders[0][0]})")
        elif port_in_use(port):
            busy.append(f"{port} (a host process)")
    if not busy:
        detail = "80 and 443 are free" if not ours else f"{', '.join(ours)} held by Ephemeral's Traefik"
        return CheckResult("ports", "ok", detail)
    fix = (
        "stop whatever listens there (find it with: sudo ss -ltnp 'sport = :80', "
        "or lsof -nP -iTCP:80 -sTCP:LISTEN on macOS)"
    )
    if ingress == "acme":
        return CheckResult(
            "ports", "fail",
            f"port {', '.join(busy)} in use; acme mode needs 80 and 443 for Traefik",
            fix,
        )
    return CheckResult(
        "ports", "warn",
        f"port {', '.join(busy)} in use; Traefik publishes 80/443 on the host in every "
        "ingress mode, so 'ephemeral start' fails until they are free",
        fix + ", or remap Traefik's ports in docker-compose.override.yml",
    )


def desktop_signals(system: str, environ: dict[str, str]) -> list[str]:
    if system == "Darwin":
        return ["macOS desktop"]
    if system == "Windows":
        return ["Windows desktop"]
    return [
        f"{var}={environ[var]}"
        for var in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_CURRENT_DESKTOP")
        if environ.get(var)
    ]


def foreign_containers() -> list[str]:
    code, out = capture(
        "docker", "ps", "--format",
        '{{.Names}}|{{.Label "com.docker.compose.project"}}'
        '|{{.Label "ephemeral.managed"}}|{{.Label "ephemeral.preview"}}',
    )
    if code != 0:
        return []
    names = []
    for line in out.splitlines():
        name, project, managed, preview = (line.split("|") + ["", "", ""])[:4]
        if name and not _is_ephemeral_container(project, managed, preview):
            names.append(name)
    return names


def check_dedicated_host(system: str, environ: dict[str, str]) -> CheckResult | None:
    """W2.8: warn once when the host does not look dedicated. None = skipped."""
    if environ.get("EPHEMERAL_SKIP_HOST_WARNING", "").lower() in _TRUTHY:
        return None
    if (REPO_DIR / STATE_DIR_NAME / HOST_WARNING_MARKER).exists():
        return None
    signals = desktop_signals(system, environ)
    others = foreign_containers()
    if others:
        shown = ", ".join(others[:3]) + (" ..." if len(others) > 3 else "")
        signals.append(f"{len(others)} other container(s) running ({shown})")
    if not signals:
        return CheckResult("dedicated host", "ok", "no desktop session or other containers")
    return CheckResult(
        "dedicated host", "warn",
        "this host does not look dedicated: " + "; ".join(signals) + ". Ephemeral "
        "controls the Docker socket (root-equivalent) and runs PR code here",
        "use a dedicated VM (docs/SECURITY-MODEL.md); this warning is shown once "
        "(EPHEMERAL_SKIP_HOST_WARNING=1 silences it)",
    )


def mark_host_warning_shown() -> None:
    state = REPO_DIR / STATE_DIR_NAME
    state.mkdir(exist_ok=True)
    ignore = state / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    (state / HOST_WARNING_MARKER).write_text(
        time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()), encoding="utf-8"
    )


def collect_checks(groups: set[str]) -> list[CheckResult]:
    results: list[CheckResult] = []
    system = platform.system()
    if "host" in groups or "versions" in groups:
        info_ = docker_info()
        if "host" in groups:
            results.append(
                check_platform(
                    system, platform.machine(), platform.release(),
                    (info_ or {}).get("operating_system", ""),
                )
            )
        results.append(check_docker_version(info_))
        results.append(check_compose_version())
        results.append(check_disk((info_ or {}).get("root_dir", "")))
    if "ports" in groups:
        results.append(check_ports(ingress_mode()))
    if "dedicated" in groups:
        dedicated = check_dedicated_host(system, dict(os.environ))
        if dedicated is not None:
            results.append(dedicated)
    return results


def report_checks(results: list[CheckResult], *, warn_only: bool) -> bool:
    """Print every result (each problem with a one-line fix); True if a
    hard failure remains (always False with ``warn_only``)."""
    failed = False
    for result in results:
        line = f"{result.name}: {result.detail}"
        if result.status == "ok":
            ok(line)
            continue
        if result.status == "fail" and not warn_only:
            print(f"{Ansi.paint(Ansi.RED, '✖')} {line}")
            failed = True
        else:
            suffix = " (ignored: --skip-preflight)" if result.status == "fail" else ""
            warn(line + suffix)
        print(f"    Fix: {result.fix}")
    return failed


def is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def cmd_preflight(args: argparse.Namespace) -> int:
    groups = {"host": {"host", "dedicated"}, "ports": {"ports"}}.get(
        args.only or "", {"host", "dedicated", "ports"}
    )
    warn_only = args.warn_only or effective_env("EPHEMERAL_SKIP_PREFLIGHT").lower() in _TRUTHY
    info("Preflight checks")
    results = collect_checks(groups)
    failed = report_checks(results, warn_only=warn_only)
    if any(r.name == "dedicated host" and r.status == "warn" for r in results):
        mark_host_warning_shown()
        if not args.non_interactive and not warn_only and not failed and is_interactive():
            try:
                input("Press Enter to continue on this host, or Ctrl-C to abort. ")
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
    if failed:
        print(
            "Preflight failed. Fix the items above, or re-run with --skip-preflight "
            "(EPHEMERAL_SKIP_PREFLIGHT=1) to continue anyway, unsupported."
        )
        return 1
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Run scripts/smoke-check.sh, then the host checks (text mode only).

    The smoke check's exit code wins; otherwise a failed host check makes
    doctor exit 1. --json output stays the smoke check's JSON array.
    """
    script = REPO_DIR / "scripts" / "smoke-check.sh"
    if not script.is_file():
        fail(f"{script} not found. Is the repo intact?")
    extra = (["--json"] if args.json else []) + (
        ["--with-preview"] if args.with_preview else []
    )
    try:
        proc = subprocess.run(
            ["bash", str(script), *extra], cwd=str(REPO_DIR), check=False
        )
    except FileNotFoundError:
        fail("bash not found on PATH.")
    if args.json:
        return proc.returncode
    print()
    info("Host checks")
    host_failed = report_checks(collect_checks({"versions", "ports"}), warn_only=False)
    if proc.returncode:
        return proc.returncode
    return 1 if host_failed else 0


# --- ephemeral init: GitHub App manifest flow -----------------------------

GITHUB_WEB_URL = "https://github.com"
GITHUB_API_URL = "https://api.github.com"
INIT_TIMEOUT_SECONDS = 600
APP_PERMISSIONS = {
    "contents": "read",
    "pull_requests": "write",
    "statuses": "write",
    "deployments": "write",
    "metadata": "read",
}
_CODE_RE = re.compile(r"[A-Za-z0-9_-]{1,200}")
_HOST_RE = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")
SECRETS_DIR_NAME = "secrets"
PEM_FILE_NAME = "github-app.pem"


def default_app_name() -> str:
    host = _slug(socket.gethostname().split(".")[0]) or "host"
    return f"ephemeral-{host}"[:34]  # GitHub App names max 34 chars


def build_manifest(
    *, name: str, webhook_host: str, redirect_url: str, url: str | None = None
) -> dict[str, Any]:
    """The GitHub App manifest ("Registering a GitHub App from a manifest")."""
    return {
        "name": name,
        "url": url or f"https://{webhook_host}",
        "hook_attributes": {"url": f"https://{webhook_host}/webhook", "active": True},
        "redirect_url": redirect_url,
        "public": False,
        "default_events": ["pull_request"],
        "default_permissions": dict(APP_PERMISSIONS),
    }


def manifest_post_url(state: str, org: str | None = None) -> str:
    query = urllib.parse.urlencode({"state": state})
    if org:
        owner = urllib.parse.quote(org, safe="")
        return f"{GITHUB_WEB_URL}/organizations/{owner}/settings/apps/new?{query}"
    return f"{GITHUB_WEB_URL}/settings/apps/new?{query}"


def render_manifest_page(manifest: dict[str, Any], action_url: str) -> str:
    """Local page that auto-POSTs the manifest form to GitHub."""
    value = html.escape(json.dumps(manifest), quote=True)
    action = html.escape(action_url, quote=True)
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Ephemeral: create GitHub App</title></head><body>"
        "<p>Redirecting to GitHub to create the Ephemeral GitHub App...</p>"
        f"<form id='manifest' method='post' action='{action}'>"
        f"<input type='hidden' name='manifest' value='{value}'>"
        "<button type='submit'>Continue to GitHub</button></form>"
        "<script>document.getElementById('manifest').submit();</script>"
        "</body></html>"
    )


def state_matches(expected: str, received: str | None) -> bool:
    if not received:
        return False
    return hmac.compare_digest(expected.encode(), str(received).encode())


def convert_manifest_code(
    code: str,
    *,
    api_url: str = GITHUB_API_URL,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Exchange the one-time manifest code for the App's credentials."""
    if not _CODE_RE.fullmatch(code or ""):
        raise ValueError("invalid manifest code")
    request = urllib.request.Request(
        f"{api_url}/app-manifests/{code}/conversions",
        data=b"",
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ephemeral-cli",
        },
    )
    try:
        with opener(request, timeout=30) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"GitHub rejected the manifest code (HTTP {exc.code})"
        ) from None
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"Could not reach GitHub: {exc}") from None
    try:
        data = json.loads(body)
    except ValueError:
        raise RuntimeError("GitHub returned a non-JSON conversion response") from None
    if not isinstance(data, dict):
        raise RuntimeError("GitHub returned an unexpected conversion response")
    missing = [k for k in ("id", "pem", "html_url") if not data.get(k)]
    if missing:
        raise RuntimeError(f"conversion response is missing {', '.join(missing)}")
    return data


def upsert_env(path: Path, updates: dict[str, str]) -> None:
    """Set KEY=VALUE pairs in a .env file in place (written with mode 0600).

    Existing keys are replaced on their own line, other lines (comments
    included) are preserved, and new keys are appended.
    """
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pending = dict(updates)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        key = stripped.partition("=")[0].strip() if "=" in stripped else ""
        if key and not stripped.startswith("#") and key in pending:
            out.append(f"{key}={pending.pop(key)}")
        else:
            out.append(line)
    out.extend(f"{key}={value}" for key, value in pending.items())
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def write_private_key(repo_dir: Path, pem: str) -> Path:
    """Write the App key to <repo>/secrets/github-app.pem (0600, gitignored)."""
    secrets_dir = repo_dir / SECRETS_DIR_NAME
    secrets_dir.mkdir(mode=0o700, exist_ok=True)
    key_path = secrets_dir / PEM_FILE_NAME
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(pem if pem.endswith("\n") else pem + "\n")
    os.chmod(key_path, 0o600)
    return key_path


def apply_app_credentials(
    conversion: dict[str, Any],
    *,
    repo_dir: Path,
    env_file: Path,
    webhook_host: str | None = None,
) -> dict[str, str]:
    """Persist the converted App credentials; returns non-secret facts only."""
    key_path = write_private_key(repo_dir, str(conversion["pem"]))
    webhook_secret = str(conversion.get("webhook_secret") or "")
    generated_secret = not webhook_secret
    if generated_secret:
        webhook_secret = secrets.token_hex(32)
    updates = {
        "GITHUB_APP_ID": str(conversion["id"]),
        "GITHUB_WEBHOOK_SECRET": webhook_secret,
        "GITHUB_APP_PRIVATE_KEY_PATH": str(key_path),
    }
    if conversion.get("client_id"):
        updates["GITHUB_APP_CLIENT_ID"] = str(conversion["client_id"])
    if webhook_host:
        updates["EPHEMERAL_TUNNEL_HOST"] = webhook_host
    upsert_env(env_file, updates)
    html_url = str(conversion["html_url"]).rstrip("/")
    return {
        "app_id": str(conversion["id"]),
        "html_url": html_url,
        "install_url": f"{html_url}/installations/new",
        "key_path": str(key_path),
        "generated_secret": "yes" if generated_secret else "",
    }


class _ManifestServer(HTTPServer):
    page: str = ""
    state: str = ""
    converter: Callable[[str], dict[str, Any]]
    result: dict[str, Any] | None = None
    error: str | None = None


class _ManifestHandler(BaseHTTPRequestHandler):
    server: _ManifestServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # keep the terminal quiet (and the code out of it)

    def _reply(self, status: int, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/":
            self._reply(200, self.server.page)
            return
        if parsed.path != "/callback":
            self._reply(404, "not found")
            return
        params = urllib.parse.parse_qs(parsed.query)
        if not state_matches(self.server.state, (params.get("state") or [None])[0]):
            self._reply(400, "<p>State mismatch; ignoring this callback.</p>")
            return
        code = (params.get("code") or [""])[0]
        try:
            self.server.result = self.server.converter(code)
        except (ValueError, RuntimeError) as exc:
            self.server.error = str(exc)
            self._reply(502, f"<p>App creation failed: {html.escape(str(exc))}</p>")
            return
        self._reply(
            200,
            "<p>Ephemeral GitHub App created. You can close this tab and "
            "return to the terminal.</p>",
        )


def run_manifest_flow(
    manifest_for: Callable[[str], dict[str, Any]],
    *,
    org: str | None = None,
    open_browser: Callable[[str], Any] | None = webbrowser.open,
    converter: Callable[[str], dict[str, Any]] = convert_manifest_code,
    timeout: float = INIT_TIMEOUT_SECONDS,
    port: int = 0,
    on_ready: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Serve the manifest page on 127.0.0.1 and wait for GitHub's callback.

    ``manifest_for(redirect_url)`` builds the manifest once the port is
    known. Returns the conversion response; raises TimeoutError or
    RuntimeError when the flow does not complete.
    """
    server = _ManifestServer(("127.0.0.1", port), _ManifestHandler)
    try:
        bound = server.server_address[1]
        state = secrets.token_urlsafe(24)
        manifest = manifest_for(f"http://127.0.0.1:{bound}/callback")
        server.page = render_manifest_page(manifest, manifest_post_url(state, org))
        server.state = state
        server.converter = converter
        local_url = f"http://127.0.0.1:{bound}/"
        info(
            f"Opening {local_url} to create the GitHub App "
            f"(waiting up to {int(timeout // 60)} min)..."
        )
        if open_browser is None or not open_browser(local_url):
            print(f"  Open this URL in a browser on this machine: {local_url}")
        if on_ready is not None:
            on_ready(local_url)
        deadline = time.monotonic() + timeout
        while server.result is None and server.error is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for the GitHub App callback")
            server.timeout = min(remaining, 1.0)
            server.handle_request()
        if server.error is not None:
            raise RuntimeError(server.error)
        return server.result
    finally:
        server.server_close()


def resolve_webhook_host(cli_value: str | None) -> str:
    host = (
        cli_value
        or effective_env("EPHEMERAL_TUNNEL_HOST")
        or effective_env("EPHEMERAL_WEBHOOK_HOST")
    ).strip()
    if not host:
        fail(
            "No webhook host: pass --webhook-host <public hostname> or set "
            f"EPHEMERAL_TUNNEL_HOST in {ENV_FILE} (see docs/INGRESS.md)."
        )
    if not _HOST_RE.fullmatch(host):
        fail(
            "The webhook host must be a bare hostname such as "
            f"ephemeral.example.com, not {host!r}."
        )
    return host


def ssh_forward_hint(port: int) -> str:
    """Ready-to-copy ``ssh -L`` command for running init on a headless VM."""
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no passwd entry, odd environments
        user = "user"
    host = socket.gethostname() or "host"
    return f"ssh -L {port}:127.0.0.1:{port} {user}@{host}"


def cmd_init(args: argparse.Namespace) -> None:
    port = getattr(args, "port", None) or 0
    if not 0 <= port <= 65535:
        fail(f"--port must be between 1 and 65535, not {port}.")
    webhook_host = resolve_webhook_host(args.webhook_host)
    name = args.name or default_app_name()
    if read_env_file().get("GITHUB_APP_ID", "").strip():
        warn(f"{ENV_FILE} already has GITHUB_APP_ID; the new App's values replace it.")

    def manifest_for(redirect_url: str) -> dict[str, Any]:
        return build_manifest(
            name=name, webhook_host=webhook_host, redirect_url=redirect_url, url=args.url
        )

    def on_ready(local_url: str) -> None:
        bound = urllib.parse.urlsplit(local_url).port or port
        print(
            "  On a headless VM, forward the port from your laptop first, then "
            "open the URL there:\n"
            f"    {ssh_forward_hint(bound)}"
        )
        if not port:
            print(f"  (pass --port {bound} to keep the same port next time)")

    try:
        conversion = run_manifest_flow(
            manifest_for,
            org=args.org,
            open_browser=None if args.no_browser else webbrowser.open,
            port=port,
            on_ready=on_ready,
        )
    except (TimeoutError, RuntimeError, OSError) as exc:
        fail(f"GitHub App setup did not complete: {exc}")
    facts = apply_app_credentials(
        conversion,
        repo_dir=REPO_DIR,
        env_file=ENV_FILE,
        webhook_host=webhook_host if args.webhook_host else None,
    )
    ok(f"GitHub App {facts['app_id']} created: {facts['html_url']}")
    ok(
        "Wrote GITHUB_APP_ID, GITHUB_APP_CLIENT_ID, GITHUB_WEBHOOK_SECRET and "
        f"GITHUB_APP_PRIVATE_KEY_PATH to {ENV_FILE}"
    )
    ok(f"Private key saved to {facts['key_path']} (mode 0600)")
    if facts["generated_secret"]:
        warn(
            "GitHub returned no webhook secret, so one was generated. Copy "
            f"GITHUB_WEBHOOK_SECRET from {ENV_FILE} into the App's webhook settings."
        )
    print(f"Next: install it on your repos: {facts['install_url']}")
    print("Then run 'ephemeral start' (it also applies the new .env to a running stack).")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ephemeral",
        description="Manage the self-hosted Ephemeral PR preview orchestrator.",
        epilog=COMPOSE_FILES_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"ephemeral {read_version() or 'unknown'}",
        help="Print the version of this checkout (backend/app/__init__.py)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    start_parser = subparsers.add_parser("start", help="Start the Ephemeral stack and wait for health")
    start_parser.add_argument(
        "--build",
        action="store_true",
        help="Rebuild buildable images before starting. Release mode always "
        "pulls the images first; dev mode always builds the backend "
        "(see 'Compose files' below)",
    )
    start_parser.set_defaults(func=cmd_start)

    stop_parser = subparsers.add_parser("stop", help="Stop the Ephemeral stack (keeps volumes)")
    stop_parser.add_argument(
        "--purge",
        action="store_true",
        help="Also remove the egress guard's host firewall rules (kept by default, fail-safe)",
    )
    stop_parser.set_defaults(func=cmd_stop)

    status_parser = subparsers.add_parser("status", help="Show container states, health, and preview count")
    status_parser.set_defaults(func=cmd_status)

    logs_parser = subparsers.add_parser("logs", help="Follow compose logs, optionally for one service")
    logs_parser.add_argument(
        "service", nargs="?", default=None,
        help="traefik | ephemeral | egress-guard | db | cloudflared",
    )
    logs_parser.add_argument(
        "--preview",
        nargs=2,
        metavar=("OWNER/REPO", "N"),
        help="Follow the logs of one preview's compose project instead",
    )
    logs_parser.set_defaults(func=cmd_logs)

    previews_parser = subparsers.add_parser("previews", help="List previews (backend database)")
    previews_parser.add_argument("--json", action="store_true", help="Machine-readable output")
    previews_parser.set_defaults(func=cmd_previews)

    for name, helptext, func in (
        ("destroy", "Enqueue a teardown of one PR preview", cmd_destroy),
        ("rebuild", "Enqueue a rebuild of one PR preview at its recorded commit", cmd_rebuild),
    ):
        sub = subparsers.add_parser(name, help=helptext)
        sub.add_argument("repo", metavar="OWNER/REPO")
        sub.add_argument("number", metavar="N")
        sub.set_defaults(func=func)

    jobs_parser = subparsers.add_parser("jobs", help="List recent queue jobs")
    jobs_parser.add_argument("--json", action="store_true", help="Machine-readable output")
    jobs_parser.add_argument("--limit", type=int, default=None, help="Number of jobs (default 20)")
    jobs_parser.set_defaults(func=cmd_jobs)

    reconcile_parser = subparsers.add_parser("reconcile", help="Run one reconciler pass now")
    reconcile_parser.set_defaults(func=cmd_reconcile)

    update_parser = subparsers.add_parser(
        "update",
        help="Move to the latest release tag (not main), pull its images, restart",
        description=(
            "Refuses a dirty work tree; fetches tags; checks out the highest "
            "release tag (detached HEAD); pulls its images (dev mode: rebuilds "
            "the backend); writes EPHEMERAL_VERSION to .env; restarts and waits "
            "for health. Migrations run when the backend starts."
        ),
    )
    update_parser.add_argument(
        "--to", default=None, metavar="vX.Y.Z", help="Move to this release instead of the latest"
    )
    update_parser.add_argument(
        "--pre", action="store_true", help="Include prereleases (vX.Y.Z-rc.N) when picking the latest"
    )
    update_parser.set_defaults(func=cmd_update)

    preflight_parser = subparsers.add_parser(
        "preflight",
        help="Check host requirements (platform, Docker >= 24, Compose >= 2.24, disk, ports)",
    )
    preflight_parser.add_argument(
        "--only", choices=("host", "ports"), default=None,
        help="host: platform, versions, disk, dedicated-host warning; ports: 80/443",
    )
    preflight_parser.add_argument(
        "--warn-only", action="store_true",
        help="Report hard failures as warnings and exit 0 (installer --skip-preflight)",
    )
    preflight_parser.add_argument(
        "--non-interactive", action="store_true",
        help="Never pause after the one-time dedicated-host warning",
    )
    preflight_parser.set_defaults(func=cmd_preflight)

    install_cmd_parser = subparsers.add_parser(
        "install-command", help="Print the canonical install command for this version"
    )
    install_cmd_parser.set_defaults(func=lambda _args: print(install_command()))

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Run the live-host smoke check (scripts/smoke-check.sh), then host checks",
    )
    doctor_parser.add_argument("--json", action="store_true", help="JSON output")
    doctor_parser.add_argument(
        "--with-preview",
        action="store_true",
        help="Also seed and verify a fake preview route",
    )
    doctor_parser.set_defaults(func=cmd_doctor)

    init_parser = subparsers.add_parser(
        "init", help="Create the GitHub App via the manifest flow and write .env"
    )
    init_parser.add_argument("--org", default=None, help="Create the App under this organization")
    init_parser.add_argument("--name", default=None, help="App name (default ephemeral-<hostname>)")
    init_parser.add_argument(
        "--webhook-host",
        default=None,
        help="Public webhook hostname (default: EPHEMERAL_TUNNEL_HOST from .env)",
    )
    init_parser.add_argument(
        "--url", default=None, help="App homepage URL (default https://<webhook-host>)"
    )
    init_parser.add_argument(
        "--port",
        type=int,
        default=0,
        metavar="N",
        help="Local port for the setup page (default: a random free port); "
        "pick one to forward it with 'ssh -L N:127.0.0.1:N' on a headless VM",
    )
    init_parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the local URL instead of opening a browser",
    )
    init_parser.set_defaults(func=cmd_init)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = args.func(args)
    return int(result or 0)


if __name__ == "__main__":
    sys.exit(main())

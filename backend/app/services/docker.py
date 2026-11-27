"""Docker / Compose preview pipeline.

Every preview is a Compose project: the PR head is fetched from the base
repo (``refs/pull/<n>/head``), the compose file (or one synthesized for a
bare Dockerfile) is policed twice (raw YAML, then the normalized model),
a generated override file adds ownership labels, limits, hardening,
project-scoped ``eph*`` networks and Traefik routing, then ``build`` →
``up --wait`` → Traefik joins the preview's edge network → HTTP readiness
probe. Also: the egress-guard probe, teardown helpers (Traefik detach
first), label sweeps and the stale-image sweep.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

import docker
import httpx
import yaml
from docker.errors import DockerException, NotFound
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import PreviewEnvironment

logger = logging.getLogger(__name__)

# Shared proxy network: Traefik, the backend and cloudflared only. The
# name must match the explicit ``name:`` in the root docker-compose.yml
# and providers.docker.network in the Traefik command there (the default
# network for the backend's own router). Previews NEVER join it (W2.1):
# each preview's web service sits on its own edge network
# (``edge_network(project)``) and the backend connects Traefik to that.
NETWORK_NAME = "ephemeral-proxy"
# Control-plane network: the backend container and Postgres only.
# Preview containers are never attached to it: the override only names
# project-local networks and the policy rejects every other network.
CONTROL_NETWORK_NAME = "ephemeral-control"
# Networks Traefik must never be detached from by preview cleanup.
_RESERVED_NETWORKS = frozenset({NETWORK_NAME, CONTROL_NETWORK_NAME})
# Linux bridge ifname for every preview network: "eph" + 12 hex = 15
# chars (IFNAMSIZ - 1). The host egress guard matches interfaces ``eph+``.
BRIDGE_NAME_OPT = "com.docker.network.bridge.name"
BRIDGE_PREFIX = "eph"


def edge_network(project: str) -> str:
    """The preview's edge network: its project ``default`` network, the
    one Traefik is connected to (contract C2)."""
    return f"{project}_default"


def bridge_ifname(network_name: str) -> str:
    """Host bridge interface name for a preview network (contract C1)."""
    digest = hashlib.sha1(  # noqa: S324 - naming hash, not security
        network_name.encode("utf-8")
    ).hexdigest()[:12]
    return f"{BRIDGE_PREFIX}{digest}"


# Isolated builders (H3): per-repo docker-container buildx builders on a
# guarded bridge ("ephbuild0" matches the guard's ``eph+``), so every
# build-time fetch, FROM pull and RUN step leaves through the guard and
# FROM never resolves from the daemon's local image store.
BUILD_NETWORK = "ephemeral-build"
BUILD_BRIDGE = "ephbuild0"
BUILDER_PREFIX = "ephemeral-b-"
# buildx names a docker-container node's container buildx_buildkit_<node>,
# node = <builder>0.
BUILDX_CONTAINER_PREFIX = "buildx_buildkit_"
BUILDX_TIMEOUT = 300
_BUILDER_LOCK = threading.Lock()


def builder_name(repo_full_name: str) -> str:
    """``ephemeral-b-<preview_scope(repo)>``: one builder per repo."""
    from app.services.github import preview_scope

    return f"{BUILDER_PREFIX}{preview_scope(repo_full_name.strip().lower())}"


def builder_container_name(name: str) -> str:
    return f"{BUILDX_CONTAINER_PREFIX}{name}0"

# Image repo-name prefixes owned by this service: compose-built stack
# images (<project>-<service>, project = ephemeral-pr-<n>-<scope>; the
# override forces that name on every built service) and images left by
# pre-V2 per-SHA builds (ephemeral-preview:<sha>). Only these are ever
# force-deleted by the stale sweep.
_SWEEPABLE_IMAGE_PREFIXES = ("ephemeral-preview:", "ephemeral-pr-")

# Dedicated bounded pool for docker/git blocking work. Using the loop's
# default executor (up to 32 threads) let a webhook flood of slow clones/
# builds starve ALL async offloading; two workers keep the pipeline
# serialized per host without starving the event loop.
_DOCKER_EXECUTOR = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="ephemeral-docker"
)


def get_docker_executor() -> ThreadPoolExecutor:
    """Return the dedicated executor for docker/git blocking work."""
    return _DOCKER_EXECUTOR


def shutdown_docker_executor() -> None:
    """Release the dedicated executor's threads (process shutdown).

    A fresh pool takes its place so any straggling caller after a
    lifespan restart never submits into a shut-down pool.
    """
    global _DOCKER_EXECUTOR  # noqa: PLW0603
    _DOCKER_EXECUTOR.shutdown(wait=False, cancel_futures=True)
    _DOCKER_EXECUTOR = ThreadPoolExecutor(
        max_workers=2, thread_name_prefix="ephemeral-docker"
    )
# Canonical compose file names in precedence order.
COMPOSE_FILES: tuple[str, ...] = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yml",
)
COMPOSE_TIMEOUT = 600
COMPOSE_CONFIG_TIMEOUT = 60
COMPOSE_BUILD_TIMEOUT = 900
# `up --wait` is bounded by --wait-timeout; the margin covers image pulls
# and container (re)creation before waiting starts.
COMPOSE_UP_MARGIN = 300
READY_POLL_INTERVAL = 2.0
_TRAEFIK_NOT_FOUND = "404 page not found"
WEB_LABEL_KEY = "ephemeral.web"
WEB_LABEL_VALUE = "true"
HARDEN_LABEL_KEY = "ephemeral.harden"


DNS_LABEL_MAX = 63


def preview_host_label(pr_number: int, scope: str | None = None) -> str:
    """First DNS label of a preview hostname: ``pr-<n>[-<scope>]``.

    Always lowercase and at most 63 chars (RFC 1035 label limit). A
    label that would overflow (only possible for an oversized caller-
    supplied scope) is shortened deterministically, keeping a hash of
    the full label so distinct inputs stay distinct.
    """
    label = f"pr-{pr_number}-{scope}" if scope else f"pr-{pr_number}"
    label = label.lower()
    if len(label) > DNS_LABEL_MAX:
        digest = hashlib.sha1(  # noqa: S324 - naming hash, not security
            label.encode("utf-8")
        ).hexdigest()[:6]
        label = f"{label[: DNS_LABEL_MAX - 7].rstrip('-')}-{digest}"
    return label


def preview_hostname(pr_number: int, domain: str, scope: str | None = None) -> str:
    """Build the preview hostname for a PR.

    ``scope`` (``github.preview_scope(owner/repo)``) keeps hostnames
    unique per (repo, PR) — PR numbers are only unique per repository.
    """
    return f"{preview_host_label(pr_number, scope)}.{domain}"


def find_compose_file(repo_path: Path) -> Path | None:
    """Return the first canonical compose file under repo_path.

    Precedence: compose.yaml > compose.yml > docker-compose.yml.
    """
    for name in COMPOSE_FILES:
        candidate = Path(repo_path) / name
        if candidate.is_file():
            return candidate
    return None


def _sanitize_process_output(
    raw: bytes | None, *, limit: int = 2000
) -> str:
    """Make subprocess output safe for operator logs.

    PR-supplied build output flows through compose stderr into raised
    errors: strip ANSI escapes/control characters (terminal injection)
    and keep only a bounded tail (the error is at the end).
    """
    if not raw:
        return ""
    text = raw.decode(errors="replace")
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = "".join(ch for ch in text if ch.isprintable() or ch in "\n\t")
    if len(text) > limit:
        text = "…" + text[-limit:]
    return text.strip()


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?]*[A-Za-z]"  # CSI sequences
    r"|\x1b\][^\x07]*\x07"  # OSC sequences (window title etc.)
)


def _parse_image_created(value: Any) -> float | None:
    """Parse docker-py's image ``Created`` into epoch seconds.

    Accepts int/float epochs or ISO-8601 strings such as
    ``2026-09-16T18:29:05.159194429Z`` (nanosecond fraction, ``Z``).
    Returns None when unparseable.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    match = re.match(
        r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", text
    )
    if not match:
        return None
    base, frac, tz = match.groups()
    text = base + (f".{frac[:6]}" if frac else "") + tz
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


# --- Minimal subprocess environment (S1) ------------------------------------

# Compose interpolates ``${VAR}`` from its own process environment, so
# every docker/git subprocess gets an explicit, minimal env instead of
# inheriting the backend's (GITHUB_WEBHOOK_SECRET, DATABASE_URL, ...).
# HOME points at a dedicated empty dir so the backend user's ~/.docker
# and ~/.gitconfig are never consulted.
_SUBPROCESS_HOME = "/tmp/ephemeral-home"
_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SUBPROCESS_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "DOCKER_HOST",
        "DOCKER_BUILDKIT",
        "COMPOSE_BAKE",
        "GIT_TERMINAL_PROMPT",
    }
)
# Added (only) to compose build calls: selects the per-repo isolated
# buildx builder (H3).
BUILDER_ENV_KEY = "BUILDX_BUILDER"
_URL_CREDENTIALS_RE = re.compile(r"://[^/@\s]+@")


def _subprocess_env(
    settings: Settings, *, builder: str | None = None
) -> dict[str, str]:
    """Return the complete environment for compose/git subprocesses.

    Only the keys in ``SUBPROCESS_ENV_KEYS`` (plus ``BUILDX_BUILDER`` when
    ``builder`` is given); nothing from the backend's own environment
    leaks through except ``PATH``.
    """
    home = Path(_SUBPROCESS_HOME)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _link_cli_plugins(home)
    env = {
        "PATH": os.environ.get("PATH") or _DEFAULT_PATH,
        "HOME": str(home),
        "DOCKER_HOST": settings.docker_host,
        "DOCKER_BUILDKIT": "1",
        "COMPOSE_BAKE": "false",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if builder:
        env[BUILDER_ENV_KEY] = builder
    return env


# --- Disk guard (C3) --------------------------------------------------------

_GB = 1024**3
# Row statuses that occupy a preview slot (MAX_PREVIEWS cap, gauge).
ACTIVE_STATUSES = ("building", "running")
BUILDER_PRUNE_TIMEOUT = 300


def disk_free_gb(path: str) -> float:
    """Free space (GiB) on the filesystem holding ``path``."""
    return shutil.disk_usage(path).free / _GB


def disk_guard_reason(settings: Settings) -> str | None:
    """Refusal reason when free disk is below ``min_free_gb``, else None.

    Fails open (logs a warning) when the guard path cannot be inspected,
    so a misconfigured ``EPHEMERAL_DISK_GUARD_PATH`` never blocks every
    build; ``min_free_gb <= 0`` disables the guard.
    """
    threshold = settings.min_free_gb
    if threshold <= 0:
        return None
    try:
        free = disk_free_gb(settings.disk_guard_path)
    except OSError as exc:
        logger.warning(
            "Disk guard cannot inspect %r (%s); guard skipped",
            settings.disk_guard_path,
            exc,
        )
        return None
    if free < threshold:
        return (
            f"host disk low: {free:.1f} GB free (< {threshold:g} GB); "
            "preview not built"
        )
    return None


# --- Egress guard gate (W2.3, contract C3) ----------------------------------

GUARD_CACHE_SECONDS = 5.0
GUARD_CHECK_TIMEOUT = 3.0


@dataclass(frozen=True)
class GuardStatus:
    """Egress guard state: ``active`` only when running AND healthy."""

    active: bool
    detail: str


# (docker_host, container) -> (monotonic expiry, status)
_guard_cache: dict[tuple[str, str], tuple[float, GuardStatus]] = {}


def reset_guard_cache() -> None:
    """Forget cached guard probes (tests, and after operator changes)."""
    _guard_cache.clear()


def inspect_egress_guard(settings: Settings) -> GuardStatus:
    """Inspect the guard container. Blocking; never raises.

    Any Docker API failure is "inactive" (fail closed).
    """
    name = settings.guard_container
    try:
        client = docker.DockerClient(
            base_url=settings.docker_host, timeout=int(GUARD_CHECK_TIMEOUT)
        )
        try:
            attrs = client.containers.get(name).attrs or {}
        finally:
            client.close()
    except NotFound:
        return GuardStatus(False, f"container '{name}' not found")
    except Exception as exc:  # noqa: BLE001 - fail closed on any API error
        return GuardStatus(False, f"Docker API error ({type(exc).__name__})")
    state = attrs.get("State") or {}
    status = str(state.get("Status") or "unknown")
    if status != "running":
        return GuardStatus(False, f"container '{name}' is {status}")
    health = (state.get("Health") or {}).get("Status")
    if health != "healthy":
        return GuardStatus(
            False, f"container '{name}' health is {health or 'not reported'}"
        )
    return GuardStatus(True, f"container '{name}' is running and healthy")


async def egress_guard_status(settings: Settings | None = None) -> GuardStatus:
    """Cached (≤ ``GUARD_CACHE_SECONDS``), time-bounded guard probe.

    Runs on the default thread pool, not the docker executor, so /health
    and the gate never queue behind long builds.
    """
    settings = settings or get_settings()
    key = (settings.docker_host, settings.guard_container)
    now = time.monotonic()
    cached = _guard_cache.get(key)
    if cached is not None and cached[0] > now:
        return cached[1]
    try:
        status = await asyncio.wait_for(
            asyncio.to_thread(inspect_egress_guard, settings), GUARD_CHECK_TIMEOUT
        )
    except (asyncio.TimeoutError, TimeoutError):
        status = GuardStatus(False, "Docker API timeout")
    _guard_cache[key] = (time.monotonic() + GUARD_CACHE_SECONDS, status)
    return status


def egress_guard_label(status: GuardStatus, settings: Settings) -> str:
    """``/health`` value: active | inactive | unguarded (C4)."""
    if status.active:
        return "active"
    return "unguarded" if settings.allow_unguarded else "inactive"


def _link_cli_plugins(home: Path) -> None:
    """Expose only the real user's docker CLI plugins in the isolated HOME.

    Docker Desktop (and per-user Linux installs) put the compose plugin
    in ``~/.docker/cli-plugins``; without it ``docker compose`` is not a
    command. Only that directory is linked — never ``config.json``
    (registry credentials) or the rest of ``~/.docker``.
    """
    real_home = os.environ.get("HOME")
    if not real_home:
        return
    source = Path(real_home) / ".docker" / "cli-plugins"
    if not source.is_dir() or source.resolve() == (home / ".docker" / "cli-plugins").resolve():
        return
    target = home / ".docker" / "cli-plugins"
    try:
        target.parent.mkdir(mode=0o700, exist_ok=True)
        if not target.is_symlink() and not target.exists():
            target.symlink_to(source, target_is_directory=True)
    except OSError:
        logger.debug("Could not link docker CLI plugins into %s", home, exc_info=True)


def _redact_url_credentials(text: str) -> str:
    """Mask ``user:token@`` userinfo in URLs echoed by git errors."""
    return _URL_CREDENTIALS_RE.sub("://***@", text)


class DockerServiceError(Exception):
    """Base exception for Docker service errors.

    ``output`` optionally carries the raw process output behind the
    failure (for the sanitized PR log tail); the message stays short.
    """

    def __init__(self, message: str = "", *, output: bytes | str | None = None) -> None:
        super().__init__(message)
        self.output = output


class LabelPolicyError(DockerServiceError):
    """An image or container carries traefik/ephemeral labels the server
    did not set (H1)."""


# --- Compose privilege filter (CRITICAL-2, S2, S3) --------------------------
#
# First policy pass: a denylist over the raw YAML, run BEFORE Compose
# resolves anything (include / extends.file / interpolation). The
# normalized-model allowlist below is the second pass. Every check fails
# closed: anything the filter cannot reason
# about (other files, interpolated values, paths outside the checkout)
# is rejected rather than assumed safe.

_SOCK = "/var/run/docker.sock"
_HOST_ROOT = "/"
_TRUTHY = frozenset({"true", "yes", "y", "on", "1"})
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_URL_CONTEXT_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://|git@)")
# Keys whose values decide host exposure: a ``$`` there means the real
# value is only known after Compose interpolates it, i.e. after this
# filter ran (``privileged: ${P:-true}`` would otherwise pass).
_INTERPOLATION_GUARDED_KEYS: tuple[str, ...] = (
    "privileged",
    "pid",
    "ipc",
    "uts",
    "network_mode",
    "userns_mode",
    "cgroup",
    "cap_add",
    "devices",
    "security_opt",
    "volumes",
    "secrets",
    "configs",
    "env_file",
    "build",
    "networks",
    "ports",
    "extends",
    "deploy",
    "oom_kill_disable",
)
_FORBIDDEN_SERVICE_KEYS: dict[str, str] = {
    "sysctls": "kernel parameters cannot be changed",
    "volumes_from": "mounting other containers' volumes is not allowed",
    "runtime": "alternative container runtimes are not allowed",
    "cgroup_parent": "custom cgroup parents are not allowed",
    "device_cgroup_rules": "device access is not allowed",
    "gpus": "device access is not allowed",
    "external_links": "linking containers outside the stack is not allowed",
    # Compose reads the file while normalizing (before pass 2 runs), so
    # it is refused here, before `docker compose config` (L2).
    "label_file": "label files are read from the host and are not allowed",
}
_FORBIDDEN_BUILD_KEYS: tuple[str, ...] = (
    "additional_contexts",
    "network",
    "privileged",
    "entitlements",
    "secrets",
    "ssh",
    "extra_hosts",
)
_ALLOWED_SECURITY_OPTS = frozenset(
    {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}
)


def _normalized(path: str | None) -> str:
    """Canonical form used for deny-pattern matching only.

    Collapses ``.``, ``..``, and duplicate slashes so non-canonical
    spellings of the docker socket or host root cannot slip past the
    comparisons; callers keep the raw entry in error messages.
    """
    stripped = (path or "").strip()
    if not stripped:
        return ""
    normalized = posixpath.normpath(stripped)
    # "/" stays distinguishable from the empty string so the
    # host-root check still matches.
    return normalized or "/"


def _short_mount_parts(entry: str) -> tuple[str, str] | None:
    """Split a short-form volume ``src:dst[:mode]`` into (src, dst).

    Returns None for anonymous volumes (a lone container path). Windows
    drive-letter sources are handled by the caller.
    """
    parts = entry.split(":")
    if len(parts) < 2:
        return None
    return parts[0], parts[1]


def _is_named_volume(source: str) -> bool:
    """True iff a mount source names a volume rather than a host path."""
    source = source.strip()
    return bool(source) and not (
        source.startswith(("/", ".", "~")) or "/" in source or "\\" in source
    )


def _truthy(value: Any) -> bool:
    """Compose-style boolean, including string spellings (``"true"``)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in _TRUTHY


def _present(value: Any) -> bool:
    """Set to anything other than null / an empty value."""
    return value is not None and value not in ("", [], {})


def _unsafe_path(path: str) -> bool:
    """Absolute, home-relative, or ``..``-traversing path."""
    stripped = path.strip()
    if stripped.startswith(("/", "~", "\\")) or _WINDOWS_DRIVE_RE.match(
        stripped
    ):
        return True
    return ".." in re.split(r"[\\/]", stripped)


def _escapes(base_dir: Path | None, relative: str) -> bool:
    """True when ``relative`` resolves (symlinks included) outside base."""
    if base_dir is None:
        return False
    root = base_dir.resolve()
    try:
        (root / relative).resolve().relative_to(root)
    except ValueError:
        return True
    return False


def _volume_violation(where: str, entry: Any) -> str | None:
    """Return a violation for a service ``volumes`` entry, or None."""
    if isinstance(entry, dict):
        source = str(entry.get("source") or "")
        target = str(entry.get("target") or "")
        if "type" in entry:
            mount_type = str(entry.get("type")).strip().lower()
        else:
            # No explicit type: classify by the source like short syntax
            # (fail closed rather than assume "volume").
            mount_type = (
                "volume" if not source or _is_named_volume(source) else "bind"
            )
        if mount_type in ("volume", "tmpfs"):
            return None
        if mount_type != "bind":
            return (
                f"{where}: volume {entry} uses mount type '{mount_type}' "
                "(only named volumes and tmpfs are allowed)"
            )
    else:
        raw = str(entry)
        if _WINDOWS_DRIVE_RE.match(raw):
            source, target = raw, ""
        else:
            parsed = _short_mount_parts(raw)
            if parsed is None:
                return None  # anonymous volume
            source, target = parsed
            if _is_named_volume(source):
                return None

    norm_source, norm_target = _normalized(source), _normalized(target)
    if norm_source == _SOCK or norm_target == _SOCK:
        return f"{where}: mounts {entry}"
    if norm_source == _HOST_ROOT or norm_source.startswith("/.."):
        return f"{where}: bind-mounts the host root ({entry})"
    if norm_source.startswith("/"):
        # Binds are host paths for every service, sidecars included.
        return (
            f"{where}: bind-mounts a host path ({entry}); "
            "host-path binds are not allowed"
        )
    return (
        f"{where}: bind-mounts {entry}; bind mounts are not allowed, "
        "including relative ones (the daemon resolves them on the host, "
        "not in the checkout) — use a named volume or tmpfs"
    )


def _env_file_paths(value: Any) -> list[str]:
    """Flatten ``env_file`` (string, list of strings or ``{path: ...}``)."""
    items = value if isinstance(value, list) else [value]
    paths: list[str] = []
    for item in items:
        if isinstance(item, dict):
            item = item.get("path")
        if item is not None:
            paths.append(str(item))
    return paths


def _build_violations(
    where: str, build: Any, base_dir: Path | None
) -> list[str]:
    """Violations for a service ``build`` (string or mapping form)."""
    if build is None:
        return []
    if isinstance(build, str):
        context, dockerfile, spec = build, None, {}
    elif isinstance(build, dict):
        spec = build
        context = str(build.get("context") or ".")
        dockerfile = build.get("dockerfile")
    else:
        return [f"{where}: build: {build!r} is not a valid build definition"]

    violations = [
        f"{where}: build.{key} is not allowed"
        for key in _FORBIDDEN_BUILD_KEYS
        if key in spec
    ]
    remote = bool(_URL_CONTEXT_RE.match(context.strip()))
    if not remote and (_unsafe_path(context) or _escapes(base_dir, context)):
        violations.append(
            f"{where}: build context {context!r} is outside the checkout"
        )
    elif dockerfile is not None:
        dockerfile = str(dockerfile)
        context_dir = None if remote or base_dir is None else base_dir / context
        if _unsafe_path(dockerfile) or _escapes(context_dir, dockerfile):
            violations.append(
                f"{where}: build dockerfile {dockerfile!r} is outside the "
                "checkout"
            )
    return violations


def _namespace_violations(
    where: str, service: dict[str, Any], service_names: set[str]
) -> list[str]:
    """pid/ipc/uts/network_mode/userns_mode/cgroup namespace checks."""
    violations: list[str] = []

    def _service_ref_ok(value: str) -> bool:
        return value.startswith("service:") and (
            value.split(":", 1)[1] in service_names
        )

    pid = service.get("pid")
    if pid is not None and str(pid).strip().lower() != "private":
        # "host" shares the host PID table; numbers pin an arbitrary
        # namespace value. Only "private" (or unset) is allowed.
        violations.append(f"{where}: pid: {pid} (only 'private' is allowed)")

    ipc = service.get("ipc")
    if ipc is not None:
        value = str(ipc).strip()
        if value.lower() not in ("private", "none") and not _service_ref_ok(
            value
        ):
            violations.append(
                f"{where}: ipc: {ipc} (only 'private', 'none' or "
                "'service:<service in this file>' is allowed)"
            )

    uts = service.get("uts")
    if _present(uts):
        violations.append(f"{where}: uts: {uts} (host UTS is not allowed)")

    network_mode = service.get("network_mode")
    if network_mode is not None:
        value = str(network_mode).strip()
        if value.lower() == "host":
            violations.append(f"{where}: network_mode: host")
        elif value.lower() != "none" and not _service_ref_ok(value):
            violations.append(
                f"{where}: network_mode: {network_mode} (only 'none' or "
                "'service:<service in this file>' is allowed)"
            )

    cgroup = service.get("cgroup")
    if cgroup is not None and str(cgroup).strip().lower() != "private":
        violations.append(f"{where}: cgroup: {cgroup}")

    userns_mode = service.get("userns_mode")
    if _present(userns_mode):
        violations.append(f"{where}: userns_mode: {userns_mode}")
    return violations


def _top_level_violations(document: dict[str, Any]) -> list[str]:
    """include / secrets / configs / networks / volumes at top level."""
    violations: list[str] = []
    if _present(document.get("include")):
        violations.append(
            f"include: {document['include']} (included files are never "
            "inspected by the privilege policy)"
        )
    for key in ("secrets", "configs"):
        if _present(document.get(key)):
            violations.append(
                f"top-level {key}: {document[key]} (file- or environment-"
                f"backed {key} are host mounts and are not allowed)"
            )

    for kind, default_driver in (("networks", "bridge"), ("volumes", "local")):
        section = document.get(kind)
        if section is None:
            continue
        if not isinstance(section, dict):
            violations.append(f"top-level {kind}: {section!r} is not a mapping")
            continue
        if "$" in str(section):
            violations.append(
                f"top-level {kind}: variable interpolation is not allowed "
                f"in {kind}"
            )
        for name, config in section.items():
            label = f"{kind[:-1]} '{name}'"
            config = config or {}
            if not isinstance(config, dict):
                violations.append(f"{label}: {config!r} is not a mapping")
                continue
            external = config.get("external")
            if isinstance(external, dict) or (
                external is not None and _truthy(external)
            ):
                violations.append(
                    f"{label}: external: {external} (external {kind} are "
                    "not allowed)"
                )
            explicit = config.get("name")
            if _present(explicit):
                reserved = str(explicit).strip().lower().startswith("ephemeral")
                violations.append(
                    f"{label}: name: {explicit} ("
                    + (
                        "names starting with 'ephemeral' are reserved"
                        if reserved
                        else f"explicit names escape project scoping; "
                        f"{kind} must stay project-local"
                    )
                    + ")"
                )
            driver = config.get("driver")
            if driver is not None and str(driver).strip().lower() != (
                default_driver
            ):
                violations.append(
                    f"{label}: driver: {driver} (only the default "
                    f"'{default_driver}' driver is allowed)"
                )
            if _present(config.get("driver_opts")):
                violations.append(
                    f"{label}: driver_opts: {config['driver_opts']} "
                    "(driver options are not allowed)"
                )
    return violations


def compose_privilege_violations(
    document: dict[str, Any], base_dir: Path | None = None
) -> list[str]:
    """Return human-readable violations of the preview privilege policy.

    Applies to every service, web and sidecar alike. Rejected: docker.sock and
    all bind mounts (absolute or relative), privileged mode, non-private
    pid/ipc/cgroup, any uts/userns_mode, network_mode other than ``none``
    or ``service:<local service>``, devices/cap_add/sysctls/gpus and
    other host-access keys, host port publishing, non-``no-new-
    privileges`` ``security_opt``, secrets/configs, ``include`` and
    cross-file ``extends``, ``env_file``/``build`` paths outside the
    checkout, forbidden build keys, ``$`` interpolation in security-
    relevant keys, and external / explicitly-named / non-default-driver
    networks and volumes. ``base_dir`` (the checkout) enables symlink-
    aware containment checks for ``env_file`` and ``build`` paths.
    """
    violations = _top_level_violations(document)
    services = document.get("services") or {}
    if not isinstance(services, dict):
        return [*violations, f"services: {services!r} is not a mapping"]
    service_names = {str(name) for name in services}
    networks = document.get("networks")
    declared_networks = {"default"} | (
        {str(name) for name in networks} if isinstance(networks, dict) else set()
    )

    for service_name, service in sorted(services.items(), key=lambda i: str(i[0])):
        where = f"service '{service_name}'"
        if service is None:
            continue
        if not isinstance(service, dict):
            violations.append(f"{where}: {service!r} is not a mapping")
            continue

        interpolated = [
            key
            for key in _INTERPOLATION_GUARDED_KEYS
            if key in service and "$" in str(service[key])
        ]
        for key in interpolated:
            violations.append(
                f"{where}: variable interpolation is not allowed in {key} "
                f"({key}: {service[key]})"
            )

        if "privileged" in service and _truthy(service["privileged"]):
            violations.append(f"{where}: privileged: {service['privileged']}")
        if "oom_kill_disable" in service and _truthy(service["oom_kill_disable"]):
            violations.append(f"{where}: oom_kill_disable: true")

        violations.extend(_namespace_violations(where, service, service_names))

        devices = service.get("devices") or []
        if devices:
            violations.append(
                f"{where}: devices: {devices} (no device access is allowed)"
            )
        reservations = (
            ((service.get("deploy") or {}).get("resources") or {}).get(
                "reservations"
            )
            if isinstance(service.get("deploy"), dict)
            else None
        ) or {}
        if isinstance(reservations, dict) and _present(
            reservations.get("devices")
        ):
            violations.append(
                f"{where}: deploy.resources.reservations.devices: "
                f"{reservations['devices']} (no device access is allowed)"
            )

        cap_add = service.get("cap_add") or []
        if cap_add:
            # Deny-all: any added capability is privileged-equivalent on
            # the host daemon (SYS_ADMIN is the classic escape hatch).
            violations.append(
                f"{where}: cap_add: {cap_add} (no added capabilities "
                "are allowed)"
            )

        for key, reason in _FORBIDDEN_SERVICE_KEYS.items():
            if _present(service.get(key)):
                violations.append(f"{where}: {key}: {service[key]} ({reason})")

        if _present(service.get("ports")):
            violations.append(
                f"{where}: ports: {service['ports']} (host port publishing "
                "is not allowed; Traefik routes previews)"
            )

        security_opt = service.get("security_opt") or []
        if not isinstance(security_opt, list):
            security_opt = [security_opt]
        for opt in security_opt:
            if str(opt).strip().lower() not in _ALLOWED_SECURITY_OPTS:
                violations.append(
                    f"{where}: security_opt: {opt} (only no-new-privileges "
                    "is allowed)"
                )

        for key in ("secrets", "configs"):
            if _present(service.get(key)):
                violations.append(
                    f"{where}: {key}: {service[key]} (secrets/configs are "
                    "host-backed mounts and are not allowed)"
                )

        extends = service.get("extends")
        if isinstance(extends, dict) and "file" in extends:
            violations.append(
                f"{where}: extends.file: {extends['file']} (extending "
                "services from other files is not allowed; they are never "
                "inspected)"
            )

        if "env_file" in service:
            for path in _env_file_paths(service["env_file"]):
                if _unsafe_path(path) or _escapes(base_dir, path):
                    violations.append(
                        f"{where}: env_file {path!r} is outside the checkout"
                    )

        violations.extend(
            _build_violations(where, service.get("build"), base_dir)
        )

        service_networks = service.get("networks")
        if isinstance(service_networks, (dict, list)):
            for net in service_networks:
                if str(net) not in declared_networks:
                    violations.append(
                        f"{where}: networks: '{net}' is not declared under "
                        "top-level networks (only project-local networks "
                        "are allowed)"
                    )

        for entry in service.get("volumes") or []:
            violation = _volume_violation(where, entry)
            if violation:
                violations.append(violation)
    return violations


# --- Normalized-model allowlist (plan §1.7, fixes S2/S3) --------------------
#
# Second policy pass, run on ``docker compose config --format json`` output:
# includes/extends are resolved, ``${VAR}`` interpolated, paths absolute.
# Anything not explicitly allowed is a violation.

_ALLOWED_TOP_LEVEL_KEYS = frozenset({"name", "services", "volumes", "networks"})
_ALLOWED_SERVICE_KEYS = frozenset(
    {
        # image / build
        "image", "build", "pull_policy",
        # process
        "command", "entrypoint", "working_dir", "user", "environment",
        "env_file", "labels", "healthcheck", "depends_on", "restart",
        "stop_signal", "stop_grace_period", "init", "tmpfs", "shm_size",
        "tty", "stdin_open", "profiles", "oom_score_adj",
        # networking
        "expose", "hostname", "networks", "extra_hosts", "network_mode",
        # storage
        "volumes",
        # hardening (forced again by the override)
        "read_only", "cap_drop", "security_opt",
        # resources (capped by the server maximums)
        "deploy",
    }
)
_ALLOWED_BUILD_KEYS = frozenset(
    {"context", "dockerfile", "args", "target", "labels", "cache_from"}
)
_ALLOWED_NETWORK_KEYS = frozenset(
    {"name", "driver", "ipam", "external", "internal", "labels", "attachable"}
)
_ALLOWED_VOLUME_KEYS = frozenset({"name", "driver", "external", "labels"})
# Labels a PR may set itself; every other ``ephemeral.*`` label is
# server-owned (ownership/teardown) and ``traefik.*`` would let a PR route
# another tenant's hostname to its own container.
_USER_EPHEMERAL_LABELS = frozenset({WEB_LABEL_KEY, HARDEN_LABEL_KEY, "ephemeral.port"})
_DOCKER_HUB_REGISTRIES = frozenset(
    {"docker.io", "index.docker.io", "registry-1.docker.io"}
)
# Image references a preview may never use (C1/H2), matched against the
# normalized repository path (Docker Hub registry and ``library/``
# stripped, tag/digest dropped, lowercased): local-only images of this
# server (other previews' ``ephemeral-pr-*`` builds, the e2e backend) and
# the infrastructure images that run with the Docker socket or own the
# routing table. The configured ``EPHEMERAL_IMAGE`` is added at runtime.
RESERVED_IMAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^ephemeral-"),
    re.compile(r"^ghcr\.io/[^/]+/ephemeral-backend$"),
    re.compile(r"^traefik"),
    re.compile(r"^cloudflare/cloudflared"),
)
_IP_LITERAL_RE = re.compile(r"^(?:\d{1,3}(?:\.\d{1,3}){3}|\[[0-9a-f:.]+\])$")
_REF_COMPONENT_INVALID_RE = re.compile(r"[^a-z0-9._-]")
_MAX_SHM_BYTES = 256 * 1024 * 1024


def _split_image_ref(ref: str) -> tuple[str, str]:
    """``(registry, normalized_path)`` for an image reference.

    The registry is "" for Docker Hub; the path drops tag, digest and the
    implicit ``library/`` namespace, so ``docker.io/library/traefik:v3``
    and ``traefik`` compare equal. A non-Hub registry stays in the path.
    """
    text = str(ref).strip().lower().split("@", 1)[0]
    head, sep, tail = text.rpartition("/")
    text = f"{head}{sep}{tail.split(':', 1)[0]}"
    registry = ""
    first, _, rest = text.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, text = first, rest
    if registry in _DOCKER_HUB_REGISTRIES:
        registry = ""
    if not registry and text.startswith("library/"):
        text = text[len("library/"):]
    return registry, (f"{registry}/{text}" if registry else text)


def image_ref_violation(ref: Any, settings: Settings | None = None) -> str | None:
    """Why ``ref`` may not be used by a preview service, or None."""
    settings = settings or get_settings()
    registry, path = _split_image_ref(str(ref))
    host = registry
    if host and not host.startswith("["):
        host = host.rsplit(":", 1)[0]
    elif host:
        host = host.split("]", 1)[0] + "]"
    if host == "localhost" or (host and _IP_LITERAL_RE.match(host)):
        return (
            f"image {ref!r} names a local or IP-literal registry (the daemon "
            "pulls from the host network)"
        )
    reserved = list(RESERVED_IMAGE_PATTERNS)
    configured = (settings.backend_image or "").strip()
    if configured:
        reserved.append(re.compile(f"^{re.escape(_split_image_ref(configured)[1])}$"))
    if any(pattern.search(path) for pattern in reserved):
        return (
            f"image {ref!r} is reserved (local preview images and Ephemeral's "
            "own infrastructure images cannot be used or overwritten)"
        )
    return None


def built_image_name(project: str, service: str) -> str:
    """The image name the override forces on a built service (C1).

    ``<project>-<service>``, lowercased into a valid reference component;
    a service name that needed rewriting gets a hash suffix so distinct
    services never share a tag.
    """
    raw = str(service)
    slug = _REF_COMPONENT_INVALID_RE.sub("-", raw.lower())
    slug = re.sub(r"[._-]{2,}", "-", slug).strip("._-")
    if slug != raw or not slug:
        digest = hashlib.sha1(  # noqa: S324 - naming hash, not security
            raw.encode("utf-8")
        ).hexdigest()[:6]
        slug = f"{slug}-{digest}" if slug else digest
    return f"{project.lower()}-{slug}"


def reserved_label(key: Any) -> bool:
    """``traefik.*``, server-owned ``ephemeral.*`` or ``com.docker.compose.*``."""
    lowered = str(key).strip().lower()
    return (
        lowered.startswith("traefik.")
        or lowered.startswith("com.docker.compose.")
        or (lowered.startswith("ephemeral.") and lowered not in _USER_EPHEMERAL_LABELS)
    )
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", re.IGNORECASE)
_SIZE_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


def parse_size(value: Any) -> int | None:
    """Bytes for a compose size (``512m``, ``"268435456"``, 1024)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    match = _SIZE_RE.match(str(value))
    if not match:
        return None
    return int(float(match.group(1)) * _SIZE_UNITS[match.group(2).lower()])


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _inside(checkout: Path, path: str | Path) -> bool:
    """True when ``path`` (absolute, or relative to the checkout) resolves
    inside the checkout, symlinks included."""
    root = Path(checkout).resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        candidate.resolve().relative_to(root)
    except (ValueError, OSError):
        return False
    return True


def _top_level_normalized_violations(model: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    project = str(model.get("name") or "")
    for key in model:
        if key not in _ALLOWED_TOP_LEVEL_KEYS and not str(key).startswith("x-"):
            violations.append(f"top-level {key} is not allowed")

    for kind, allowed_keys, default_driver in (
        ("networks", _ALLOWED_NETWORK_KEYS, "bridge"),
        ("volumes", _ALLOWED_VOLUME_KEYS, "local"),
    ):
        section = model.get(kind)
        if section is None:
            continue
        if not isinstance(section, dict):
            violations.append(f"top-level {kind} is not a mapping")
            continue
        for name, config in section.items():
            label = f"{kind[:-1]} '{name}'"
            config = config or {}
            if not isinstance(config, dict):
                violations.append(f"{label} is not a mapping")
                continue
            for key in config:
                if key not in allowed_keys:
                    violations.append(f"{label}: {key} is not allowed")
            external = config.get("external")
            if isinstance(external, dict) or (
                external is not None and _truthy(external)
            ):
                violations.append(f"{label}: external {kind} are not allowed")
            explicit = config.get("name")
            if explicit is not None and str(explicit) != f"{project}_{name}":
                violations.append(
                    f"{label}: name {explicit!r} escapes project scoping"
                )
            driver = config.get("driver")
            if driver is not None and str(driver).strip().lower() != default_driver:
                violations.append(
                    f"{label}: driver {driver!r} (only '{default_driver}')"
                )
            ipam = config.get("ipam")
            if isinstance(ipam, dict) and (
                _present(ipam.get("config")) or _present(ipam.get("driver"))
                or _present(ipam.get("options"))
            ):
                violations.append(f"{label}: custom ipam is not allowed")
    return violations


def _build_normalized_violations(
    where: str, build: Any, checkout: Path
) -> list[str]:
    if not isinstance(build, dict):
        return [f"{where}: build {build!r} is not a valid build definition"]
    violations = [
        f"{where}: build.{key} is not allowed"
        for key in build
        if key not in _ALLOWED_BUILD_KEYS
    ]
    context = str(build.get("context") or "")
    if not context or _URL_CONTEXT_RE.match(context) or not _inside(checkout, context):
        violations.append(f"{where}: build context {context!r} is outside the checkout")
        return violations
    dockerfile = build.get("dockerfile")
    if dockerfile is not None:
        target = Path(str(dockerfile))
        if not target.is_absolute():
            target = Path(context) / target
        if not _inside(checkout, target):
            violations.append(
                f"{where}: build dockerfile {dockerfile!r} is outside the checkout"
            )
    build_labels = build.get("labels") or {}
    if isinstance(build_labels, list):
        build_labels = {str(item).split("=", 1)[0]: "" for item in build_labels}
    for key in build_labels if isinstance(build_labels, dict) else []:
        if reserved_label(key):
            violations.append(f"{where}: build label {key!r} is reserved")
    for ref in build.get("cache_from") or []:
        text = str(ref).strip().lower()
        if text.startswith("type=") and not text.startswith("type=registry"):
            violations.append(f"{where}: build.cache_from {ref!r} (registry refs only)")
    return violations


def _deploy_violations(
    where: str, deploy: Any, settings: Settings | None
) -> list[str]:
    if not isinstance(deploy, dict):
        return [f"{where}: deploy {deploy!r} is not a mapping"]
    violations: list[str] = []
    for key, value in deploy.items():
        if key == "resources":
            continue
        if key == "placement" and not _present(value):
            continue  # compose emits an empty placement in normalized output
        violations.append(f"{where}: deploy.{key} is not allowed")
    resources = deploy.get("resources") or {}
    if not isinstance(resources, dict):
        return [*violations, f"{where}: deploy.resources is not a mapping"]
    for key in resources:
        if key != "limits":
            violations.append(f"{where}: deploy.resources.{key} is not allowed")
    limits = resources.get("limits") or {}
    if not isinstance(limits, dict):
        return [*violations, f"{where}: deploy.resources.limits is not a mapping"]
    settings = settings or get_settings()
    caps: dict[str, tuple[Any, Any]] = {
        "memory": (parse_size(limits.get("memory")), parse_size(settings.preview_memory)),
        "cpus": (_as_float(limits.get("cpus")), _as_float(settings.preview_cpus)),
        "pids": (_as_int(limits.get("pids")), settings.preview_pids),
    }
    for key in limits:
        if key not in caps:
            violations.append(f"{where}: deploy.resources.limits.{key} is not allowed")
    for key, (requested, cap) in caps.items():
        if key not in limits:
            continue
        if requested is None:
            violations.append(f"{where}: deploy.resources.limits.{key} is invalid")
        elif cap is not None and (requested <= 0 or requested > cap):
            violations.append(
                f"{where}: deploy.resources.limits.{key} {limits[key]} exceeds "
                f"the server maximum"
            )
    return violations


def _service_normalized_violations(
    name: str,
    service: dict[str, Any],
    model: dict[str, Any],
    checkout: Path,
    settings: Settings | None,
) -> list[str]:
    where = f"service '{name}'"
    violations: list[str] = []
    for key in service:
        if key not in _ALLOWED_SERVICE_KEYS and not str(key).startswith("x-"):
            violations.append(f"{where}: {key} is not allowed")

    if "build" in service and service["build"] is not None:
        violations.extend(
            _build_normalized_violations(where, service["build"], checkout)
        )

    env_files = service.get("env_file")
    for path in _env_file_paths(env_files) if env_files is not None else []:
        if not _inside(checkout, path):
            violations.append(f"{where}: env_file {path!r} is outside the checkout")

    for key in _service_labels(service):
        if reserved_label(key):
            violations.append(f"{where}: label {key!r} is reserved")

    image = service.get("image")
    project = str(model.get("name") or "")
    # A built service's default name (<project>-<service>) is fine: the
    # override forces its own name on built services anyway.
    own_names = {f"{project}-{name}".lower(), built_image_name(project, name)}
    if image is not None and not (
        service.get("build") is not None and str(image).strip().lower() in own_names
    ):
        reason = image_ref_violation(image, settings)
        if reason:
            violations.append(f"{where}: {reason}")

    shm = service.get("shm_size")
    if shm is not None:
        size = parse_size(shm)
        if size is None or size > _MAX_SHM_BYTES:
            violations.append(f"{where}: shm_size {shm} exceeds 256m")

    oom = service.get("oom_score_adj")
    if oom is not None and (_as_int(oom) is None or _as_int(oom) < 0):
        violations.append(f"{where}: oom_score_adj {oom} (must be >= 0)")

    extra_hosts = service.get("extra_hosts")
    if extra_hosts and "host-gateway" in str(extra_hosts):
        violations.append(f"{where}: extra_hosts host-gateway is not allowed")

    network_mode = service.get("network_mode")
    if network_mode is not None:
        value = str(network_mode)
        target = value.split(":", 1)[1] if value.startswith("service:") else None
        if value != "none" and target not in (model.get("services") or {}):
            violations.append(
                f"{where}: network_mode {value!r} (only 'none' or "
                "'service:<service in this project>')"
            )

    declared = model.get("networks")
    declared = declared if isinstance(declared, dict) else {}
    service_networks = service.get("networks") or {}
    if isinstance(service_networks, list):
        service_networks = {str(n): None for n in service_networks}
    if not isinstance(service_networks, dict):
        violations.append(f"{where}: networks is not a mapping")
        service_networks = {}
    for net, config in service_networks.items():
        if net not in declared:
            violations.append(f"{where}: network '{net}' is not project-local")
        for key in (config or {}):
            if key != "aliases":
                violations.append(f"{where}: networks.{net}.{key} is not allowed")

    declared_volumes = model.get("volumes")
    declared_volumes = declared_volumes if isinstance(declared_volumes, dict) else {}
    for entry in service.get("volumes") or []:
        if not isinstance(entry, dict):
            violations.append(f"{where}: volume {entry!r} is not normalized")
            continue
        mount_type = str(entry.get("type") or "").lower()
        source = entry.get("source")
        if mount_type == "tmpfs":
            continue
        if mount_type == "volume":
            if source and str(source) not in declared_volumes:
                violations.append(
                    f"{where}: volume source {source!r} is not project-local"
                )
            continue
        violations.append(
            f"{where}: {mount_type or 'unknown'} mount {source!r} -> "
            f"{entry.get('target')!r} (only named volumes and tmpfs are allowed)"
        )

    security_opt = service.get("security_opt") or []
    for opt in security_opt if isinstance(security_opt, list) else [security_opt]:
        if str(opt).strip().lower() not in _ALLOWED_SECURITY_OPTS:
            violations.append(f"{where}: security_opt {opt!r} (only no-new-privileges)")

    if "deploy" in service and service["deploy"] is not None:
        violations.extend(_deploy_violations(where, service["deploy"], settings))
    return violations


def normalized_policy_violations(
    model: dict[str, Any],
    checkout: Path,
    settings: Settings | None = None,
) -> list[str]:
    """Allowlist validator over ``docker compose config --format json``.

    ``model`` is the normalized project (absolute paths, interpolated
    values, includes resolved); ``checkout`` is the PR checkout every
    build context, dockerfile and env_file must resolve inside. Returns
    human-readable violations (empty = allowed).
    """
    if not isinstance(model, dict):
        return ["compose model is not a mapping"]
    violations = _top_level_normalized_violations(model)
    services = model.get("services") or {}
    if not isinstance(services, dict) or not services:
        return [*violations, "compose project defines no services"]
    for name in sorted(services, key=str):
        service = services[name]
        if not isinstance(service, dict):
            violations.append(f"service '{name}' is not a mapping")
            continue
        violations.extend(
            _service_normalized_violations(str(name), service, model, checkout, settings)
        )
    return violations


def _service_labels(service: dict[str, Any]) -> dict[str, str]:
    labels = service.get("labels") or {}
    if isinstance(labels, list):
        pairs = (str(item).split("=", 1) for item in labels)
        return {p[0]: (p[1] if len(p) > 1 else "") for p in pairs}
    return {str(k): str(v) for k, v in labels.items()} if isinstance(labels, dict) else {}


def web_service_name(model: dict[str, Any]) -> str:
    """The single service labeled ``ephemeral.web=true``."""
    services = model.get("services") or {}
    matches = sorted(
        str(name)
        for name, service in services.items()
        if isinstance(service, dict)
        and _service_labels(service).get(WEB_LABEL_KEY, "").strip().lower()
        == WEB_LABEL_VALUE
    )
    if len(matches) != 1:
        raise DockerServiceError(
            f"exactly one service must carry the label "
            f"'{WEB_LABEL_KEY}={WEB_LABEL_VALUE}' (found {len(matches)}"
            + (f": {', '.join(matches)}" if matches else "")
            + ")"
        )
    return matches[0]


def resolve_web_port(service: dict[str, Any], default_port: int) -> int:
    """``ephemeral.port`` label → lowest ``expose`` → ``default_port``."""
    raw = _service_labels(service).get("ephemeral.port", "").strip()
    if raw:
        port = _as_int(raw)
        if port is None or not 0 < port < 65536:
            raise DockerServiceError(f"invalid ephemeral.port label {raw!r}")
        return port
    exposed = [
        int(match.group(1))
        for item in service.get("expose") or []
        if (match := re.match(r"^\s*(\d+)", str(item)))
    ]
    return min(exposed) if exposed else default_port


def _yaml_str(value: Any) -> str:
    """A YAML double-quoted scalar (JSON strings are valid YAML)."""
    return json.dumps(str(value))


def _compose_literal(value: Any) -> str:
    """Escape ``$`` so Compose interpolation leaves the value intact."""
    return str(value).replace("$", "$$")


def _limit_values(service: dict[str, Any], settings: Settings) -> dict[str, str]:
    """Per-service ``deploy.resources.limits``: the server maximum, or the
    service's own lower value. Emitted as deploy limits (not mem_limit/
    cpus/pids_limit) because Compose rejects distinct values on both."""
    limits = (
        ((service.get("deploy") or {}).get("resources") or {}).get("limits") or {}
        if isinstance(service.get("deploy"), dict)
        else {}
    )
    memory = _yaml_str(_compose_literal(settings.preview_memory))
    user_mem, cap_mem = parse_size(limits.get("memory")), parse_size(settings.preview_memory)
    if user_mem and cap_mem and 0 < user_mem < cap_mem:
        memory = _yaml_str(str(user_mem))
    cpus = _yaml_str(_compose_literal(settings.preview_cpus))
    user_cpus, cap_cpus = _as_float(limits.get("cpus")), _as_float(settings.preview_cpus)
    if user_cpus and cap_cpus and 0 < user_cpus < cap_cpus:
        cpus = _yaml_str(str(user_cpus))
    pids = settings.preview_pids
    user_pids = _as_int(limits.get("pids"))
    if user_pids and 0 < user_pids < pids:
        pids = user_pids
    return {"memory": memory, "cpus": cpus, "pids": str(int(pids))}


def _override_labels(
    model: dict[str, Any],
    *,
    settings: Settings,
    repo_full_name: str,
    pr_number: int,
    sha: str,
    preview_id: str,
    router: str,
    hostname: str,
    project: str,
) -> dict[str, dict[str, str]]:
    """Per-service labels the override sets, as written in the YAML
    (``$`` doubled for Compose interpolation)."""
    from app.services.ingress import router_labels

    services = model.get("services") or {}
    web = web_service_name(model)
    ownership = {
        "ephemeral.managed": "true",
        "ephemeral.repo": repo_full_name.strip().lower(),
        "ephemeral.pr": str(pr_number),
        "ephemeral.sha": sha,
        "ephemeral.preview_id": preview_id or "",
    }
    out: dict[str, dict[str, str]] = {}
    for name in sorted(services, key=str):
        service = services[name] if isinstance(services[name], dict) else {}
        labels = {k: _compose_literal(v) for k, v in ownership.items()}
        if str(name) == web:
            port = resolve_web_port(service, settings.default_port)
            labels.update(
                {
                    "ephemeral.preview": "true",
                    WEB_LABEL_KEY: WEB_LABEL_VALUE,
                    # router_labels already escapes "$" where needed.
                    **router_labels(
                        router,
                        hostname,
                        port,
                        settings,
                        network=_compose_literal(edge_network(project)),
                    ),
                }
            )
        else:
            # Never routable, whatever the image or build labels say (H1).
            labels["traefik.enable"] = "false"
        out[str(name)] = labels
    return out


def expected_container_labels(
    model: dict[str, Any],
    *,
    settings: Settings,
    repo_full_name: str,
    pr_number: int,
    sha: str,
    preview_id: str,
    router: str,
    hostname: str,
    project: str,
) -> dict[str, dict[str, str]]:
    """Server labels every container of the project must carry, with the
    values Docker reports after Compose interpolation (H1)."""
    labels = _override_labels(
        model,
        settings=settings,
        repo_full_name=repo_full_name,
        pr_number=pr_number,
        sha=sha,
        preview_id=preview_id,
        router=router,
        hostname=hostname,
        project=project,
    )
    return {
        service: {k: v.replace("$$", "$") for k, v in values.items()}
        for service, values in labels.items()
    }


def label_policy_violations(
    service: str, labels: dict[str, Any], expected: dict[str, str]
) -> list[str]:
    """Violations of the routing/ownership label contract (H1).

    ``labels`` are a container's effective labels (image labels from the
    Dockerfile, ``build.labels`` and base images, overlaid by Compose's).
    Every ``traefik.*`` / ``ephemeral.*`` key must be one the server set,
    with the server's value; the only exceptions are the PR-owned
    ``ephemeral.harden`` / ``ephemeral.port`` and a non-``true``
    ``ephemeral.web`` on a sidecar. Every server label must be present.
    """
    where = f"service '{service}'"
    violations: list[str] = []
    for key, value in sorted((str(k), str(v)) for k, v in (labels or {}).items()):
        lowered = key.strip().lower()
        if not lowered.startswith(("traefik.", "ephemeral.")):
            continue
        if key in expected:
            if value != expected[key]:
                violations.append(
                    f"{where}: label {key!r} does not carry the server's value"
                )
            continue
        if lowered in _USER_EPHEMERAL_LABELS and key == lowered and not (
            lowered == WEB_LABEL_KEY and value.strip().lower() == WEB_LABEL_VALUE
        ):
            continue
        violations.append(
            f"{where}: label {key!r} is reserved (set by the image, its base "
            "image or build.labels; only Ephemeral may set traefik.* and "
            "ephemeral.* labels)"
        )
    for key in sorted(expected):
        if key not in (labels or {}):
            violations.append(f"{where}: server label {key!r} is missing")
    return violations


def render_override(
    model: dict[str, Any],
    *,
    settings: Settings,
    repo_full_name: str,
    pr_number: int,
    sha: str,
    preview_id: str,
    router: str,
    hostname: str,
    project: str | None = None,
    is_fork: bool = True,
) -> str:
    """Render the generated override file (plan §1.8) as YAML text.

    Written by hand so the Compose ``!reset`` tag is emitted for
    ``ports`` (Compose ≥ 2.24). Every service gets ownership labels,
    resource limits, ``cap_drop: [ALL]``, ``no-new-privileges``, no host
    ports and a restart policy. A built service gets the forced image
    name ``<project>-<service>`` (C1) and ``pull_policy: never`` (it was
    just built); any other service gets ``pull_policy: always``, so a
    locally planted image is never run (C1/H2). Sidecars get
    ``traefik.enable=false``; the web service gets the Traefik router
    labels, its project's ``default`` (edge) network and (unless the repo
    is on the harden opt-out allowlist, the PR is not from a fork, AND
    it sets ``ephemeral.harden=false``) ``read_only`` + a ``/tmp`` tmpfs.
    ``is_fork`` defaults to True: unknown origin is never trusted (H4).

    Every network of the project (``default`` included) is forced to an
    explicit project-scoped ``name: <project>_<key>``, ``external: false``
    and an ``eph<hash12>`` bridge name (contract C1): the override is the
    last compose file, so these values win over anything the PR set.
    ``project`` defaults to the normalized model's ``name``.
    """
    project = project or str(model.get("name") or "")
    if not project:
        raise DockerServiceError("compose model has no project name")
    services = model.get("services") or {}
    web = web_service_name(model)
    web_service = services[web]
    if web_service.get("network_mode") is not None:
        raise DockerServiceError(
            f"web service '{web}' cannot use network_mode: it must join its "
            "project's default (edge) network"
        )
    repo = repo_full_name.strip().lower()
    harden = True
    if _service_labels(web_service).get(HARDEN_LABEL_KEY, "").strip().lower() == "false":
        if repo in settings.harden_optout_repos_set and not is_fork:
            logger.info(
                "Hardening relaxed for %s pr=%d (harden opt-out allowlist)",
                repo, pr_number,
            )
            harden = False
        else:
            logger.warning(
                "Ignoring ephemeral.harden=false for %s pr=%d: %s",
                repo, pr_number,
                "fork PRs never relax hardening" if is_fork
                and repo in settings.harden_optout_repos_set
                else "repo is not on EPHEMERAL_HARDEN_OPTOUT_REPOS",
            )
    all_labels = _override_labels(
        model,
        settings=settings,
        repo_full_name=repo_full_name,
        pr_number=pr_number,
        sha=sha,
        preview_id=preview_id,
        router=router,
        hostname=hostname,
        project=project,
    )

    lines = ["# generated by ephemeral: never edit; one per (repo, pr)", "services:"]
    for name in sorted(services, key=str):
        service = services[name] if isinstance(services[name], dict) else {}
        labels = all_labels[str(name)]
        is_web = str(name) == web
        limits = _limit_values(service, settings)
        lines.append(f"  {_yaml_str(name)}:")
        if service.get("build") is not None:
            image = _compose_literal(built_image_name(project, str(name)))
            lines.append(f"    image: {_yaml_str(image)}")
            lines.append('    pull_policy: "never"')
        else:
            lines.append('    pull_policy: "always"')
        lines.append("    labels:")
        lines.extend(f"      {_yaml_str(k)}: {_yaml_str(v)}" for k, v in labels.items())
        lines += [
            "    deploy:",
            "      resources:",
            "        limits:",
            f"          memory: {limits['memory']}",
            f"          cpus: {limits['cpus']}",
            f"          pids: {limits['pids']}",
            '    cap_drop: ["ALL"]',
            '    security_opt: ["no-new-privileges:true"]',
            "    ports: !reset []",
            '    restart: "unless-stopped"',
        ]
        if is_web:
            declared = service.get("networks")
            if isinstance(declared, dict) and declared:
                nets = [str(n) for n in declared]
            elif isinstance(declared, list) and declared:
                nets = [str(n) for n in declared]
            else:
                nets = []
            # The edge network is always joined: Traefik reaches the web
            # service there and nowhere else (C2).
            if "default" not in nets:
                nets.append("default")
            lines.append(f"    networks: [{', '.join(_yaml_str(n) for n in nets)}]")
            if harden:
                lines.append("    read_only: true")
                lines.append('    tmpfs: ["/tmp:size=64m"]')
    declared = model.get("networks")
    keys = {str(k) for k in declared} if isinstance(declared, dict) else set()
    lines.append("networks:")
    for key in sorted(keys | {"default"}):
        full = f"{project}_{key}"
        lines += [
            f"  {_yaml_str(key)}:",
            f"    name: {_yaml_str(_compose_literal(full))}",
            "    external: false",
            "    driver_opts:",
            f"      {_yaml_str(BRIDGE_NAME_OPT)}: {_yaml_str(bridge_ifname(full))}",
        ]
    return "\n".join(lines) + "\n"


SYNTH_COMPOSE_NAME = ".ephemeral-compose.yml"


def resolve_compose_file(checkout: Path, default_port: int) -> Path:
    """The repo's compose file, or a synthesized one for a bare Dockerfile.

    Fails with "no compose file or Dockerfile in repository root" when
    neither exists. A compose file or Dockerfile that is a symlink out
    of the checkout is rejected (it would read backend files).
    """
    checkout = Path(checkout)
    found = find_compose_file(checkout)
    if found is not None:
        if not _inside(checkout, found):
            raise DockerServiceError(
                f"{found.name} resolves outside the checkout (symlink)"
            )
        return found
    dockerfile = checkout / "Dockerfile"
    if dockerfile.is_file():
        if not _inside(checkout, dockerfile):
            raise DockerServiceError("Dockerfile resolves outside the checkout (symlink)")
        target = checkout / SYNTH_COMPOSE_NAME
        if target.is_symlink() or target.exists():
            target.unlink()
        content = (
            "services:\n"
            "  web:\n"
            "    build: .\n"
            f'    labels: {{"{WEB_LABEL_KEY}": "{WEB_LABEL_VALUE}"}}\n'
            f'    environment: {{PORT: "{int(default_port)}"}}\n'
        )
        fd = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644
        )
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
        return target
    raise DockerServiceError("no compose file or Dockerfile in repository root")


# --- PR fetch (B1: R2 private repos, R3 forks, R4 superseded SHA) -----------

FETCH_TIMEOUT = 120
GIT_STEP_TIMEOUT = 60
PR_REF = "refs/ephemeral/pr"
_GITHUB_NAME_RE = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.-]*$")


class AdmissionRefusedError(DockerServiceError):
    """A build was refused before it started (disk guard, preview cap)."""


class SupersededError(Exception):
    """The PR head moved past the event SHA: skip this job silently.

    Deliberately NOT a DockerServiceError, so failure handling (state
    ``failed`` + failure notification) never catches it.
    """

    def __init__(self, expected: str, actual: str) -> None:
        super().__init__(
            f"PR head is {actual[:12]}, event SHA {expected[:12]} was superseded"
        )
        self.expected = expected
        self.actual = actual


def _basic_auth_b64(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def git_auth_env(token: str) -> dict[str, str]:
    """Env-only git auth: an ``http.extraHeader`` via GIT_CONFIG_*.

    The token never reaches argv or ``.git/config``.
    """
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {_basic_auth_b64(token)}",
    }


def scrub_secrets(text: str | None, *secrets: str | None) -> str:
    """Replace each secret (raw and as its basic-auth b64) with ``***``."""
    if not text:
        return ""
    for secret in secrets:
        if not secret:
            continue
        for variant in (secret, _basic_auth_b64(secret)):
            text = text.replace(variant, "***")
    return _redact_url_credentials(text)


LOG_TAIL_LINES = 50
LOG_TAIL_BYTES = 8 * 1024


def sanitize_log_tail(raw: bytes | str | None, *secrets: str | None) -> str:
    """Sanitized, token-scrubbed last 50 lines (≤ 8 KB) of process output."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        raw = raw.encode()
    text = scrub_secrets(_sanitize_process_output(raw, limit=LOG_TAIL_BYTES * 2), *secrets)
    text = "\n".join(text.splitlines()[-LOG_TAIL_LINES:])
    encoded = text.encode()
    if len(encoded) > LOG_TAIL_BYTES:
        text = "…" + encoded[-(LOG_TAIL_BYTES - 3):].decode(errors="ignore")
    return text




class DockerService:
    """Docker container operations for preview environments."""

    def __init__(
        self,
        settings: Settings | None = None,
        db_session: AsyncSession | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._db = db_session
        self._client: docker.DockerClient | None = None

    def _get_client(self) -> docker.DockerClient:
        """Get or create a Docker client, connecting lazily."""
        if self._client is None:
            try:
                self._client = docker.DockerClient(
                    base_url=self._settings.docker_host
                )
            except DockerException as exc:
                raise DockerServiceError(
                    f"Failed to connect to Docker daemon: {exc}"
                ) from exc
        return self._client

    # --- Traefik ↔ per-preview edge network (W2.1, contract C2) ---------

    def _traefik_sync(self, client: Any) -> Any:
        return client.containers.get(self._settings.traefik_container)

    @staticmethod
    def _attached_networks(container: Any) -> dict[str, Any]:
        attrs = getattr(container, "attrs", None) or {}
        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        return networks if isinstance(networks, dict) else {}

    def _connect_traefik_sync(self, network: str) -> bool:
        """Attach the Traefik container to ``network``. Runs in thread pool.

        Idempotent: already attached (or Docker answering "already
        exists") is success. Returns True when a new connection was made.
        Raises DockerServiceError when Traefik or the network is missing
        or the daemon refuses, so the preview is not reported ready.
        """
        if network in _RESERVED_NETWORKS:
            raise DockerServiceError(f"refusing to manage reserved network '{network}'")
        name = self._settings.traefik_container
        try:
            client = self._get_client()
            traefik = self._traefik_sync(client)
            if network in self._attached_networks(traefik):
                return False
            client.api.connect_container_to_network(traefik.id, network)
        except NotFound as exc:
            raise DockerServiceError(
                f"cannot connect Traefik container '{name}' to network "
                f"'{network}': not found (check EPHEMERAL_TRAEFIK_CONTAINER)"
            ) from exc
        except DockerException as exc:
            text = str(exc).lower()
            if "already exists" in text or "already attached" in text:
                return False
            raise DockerServiceError(
                f"cannot connect Traefik container '{name}' to network "
                f"'{network}': {exc}"
            ) from exc
        logger.info("Connected Traefik (%s) to preview network %s", name, network)
        return True

    async def connect_traefik(self, project: str) -> bool:
        """Connect Traefik to ``project``'s edge network (after ``up``)."""
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), self._connect_traefik_sync, edge_network(project)
        )

    def _ensure_traefik_edges_sync(self, projects: list[str]) -> int:
        """Re-attach Traefik to each project's edge network; best effort.

        Recreating the Traefik container drops every connection the
        backend made, so the reconciler calls this each pass. Returns the
        number of new connections; failures are logged, never raised.
        """
        connected = 0
        for project in sorted(set(projects)):
            try:
                if self._connect_traefik_sync(edge_network(project)):
                    connected += 1
            except DockerServiceError as exc:
                logger.warning("Traefik edge re-attach skipped: %s", exc)
        return connected

    async def ensure_traefik_edges(self, projects: list[str]) -> int:
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), self._ensure_traefik_edges_sync, list(projects)
        )

    def _detach_traefik_sync(self, project: str) -> list[str]:
        """Disconnect Traefik from every ``<project>_*`` network.

        Must run before any ``compose down``/network removal: a foreign
        endpoint makes the removal fail with "active endpoints". Best
        effort: "not connected"/missing Traefik is fine and every daemon
        error is logged, never raised. Returns the networks detached.
        """
        prefix = f"{project}_"
        name = self._settings.traefik_container
        try:
            client = self._get_client()
            traefik = self._traefik_sync(client)
        except NotFound:
            logger.debug("Traefik container '%s' not found; nothing to detach", name)
            return []
        except (DockerException, DockerServiceError) as exc:
            logger.warning("Cannot inspect Traefik container '%s': %s", name, exc)
            return []
        detached: list[str] = []
        for network in sorted(self._attached_networks(traefik)):
            if not network.startswith(prefix) or network in _RESERVED_NETWORKS:
                continue
            try:
                client.api.disconnect_container_from_network(
                    traefik.id, network, force=True
                )
            except NotFound:
                continue
            except DockerException as exc:
                if "not connected" in str(exc).lower():
                    continue
                logger.warning(
                    "Could not disconnect Traefik from %s: %s", network, exc
                )
                continue
            detached.append(network)
        if detached:
            logger.info("Disconnected Traefik from %s", ", ".join(detached))
        return detached

    async def detach_traefik(self, project: str) -> list[str]:
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), self._detach_traefik_sync, project
        )

    # --- Docker Compose stack support (Phase 4) ---

    def _enforce_compose_privilege_policy(
        self,
        compose_file: Path,
        repo_full_name: str | None,
        is_fork: bool = True,
    ) -> None:
        """Reject compose files declaring host-privileged constructs.

        Fail-closed: an unparseable file, a repo that is not explicitly
        trusted, and any fork PR (H4) all end up filtered.
        """
        if self._is_trusted(repo_full_name, is_fork):
            logger.info(
                "Compose privilege filter skipped: %s is on the trusted "
                "repo allowlist",
                repo_full_name,
            )
            return

        try:
            document = yaml.safe_load(compose_file.read_text())
        except (OSError, yaml.YAMLError) as exc:
            raise DockerServiceError(
                f"Cannot parse compose file {compose_file.name}: {exc}"
            ) from exc

        if not isinstance(document, dict):
            raise DockerServiceError(
                f"Compose file {compose_file.name} is not a valid "
                "compose document"
            )

        violations = compose_privilege_violations(
            document, base_dir=compose_file.parent
        )
        if violations:
            detail = "; ".join(violations)
            raise DockerServiceError(
                "Compose file rejected by the preview privilege policy "
                f"({detail}). PR-supplied stacks may not use host "
                "privileges or namespaces (privileged, pid, ipc, uts, "
                "cgroup, userns, host networking), devices or added "
                "capabilities, bind mounts (absolute or relative) or the "
                "Docker socket, host port publishing, secrets/configs, "
                "include or cross-file extends, env_file/build paths "
                "outside the checkout, variable interpolation in "
                "security-relevant keys, or external, explicitly named "
                "or reserved networks and volumes."
            )


    def compose_down(
        self,
        project: str,
        compose_file: Path | None = None,
    ) -> None:
        """Tear down a Compose stack. Runs in thread pool.

        Removes the stack's volumes, its locally built images (no image
        leak per synchronize) and orphaned containers.

        When ``compose_file`` is given it is passed explicitly via ``-f``;
        otherwise Compose falls back to the project metadata stored on the
        running containers' labels (used by teardown, which has no checkout).

        Traefik is disconnected from the project's networks first (C2);
        otherwise Compose cannot remove them ("active endpoints").
        """
        self._detach_traefik_sync(project)
        down_cmd = ["docker", "compose", "-p", project]
        if compose_file is not None:
            down_cmd += ["-f", str(compose_file)]
        down_cmd += ["down", "-v", "--rmi", "local", "--remove-orphans"]
        try:
            subprocess.run(
                down_cmd,
                check=True,
                capture_output=True,
                timeout=COMPOSE_TIMEOUT,
                env=_subprocess_env(self._settings),
            )
            logger.info(
                "Compose project '%s' torn down with volumes and local "
                "images",
                project,
            )
        except subprocess.TimeoutExpired as exc:
            raise DockerServiceError(
                f"docker compose down for project '{project}' timed out"
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise DockerServiceError(
                f"compose down failed for project '{project}': "
                f"{_sanitize_process_output(exc.stderr)}"
            ) from exc


    # --- Unified compose pipeline (B2) ---------------------------------

    def _is_trusted(self, repo_full_name: str | None, is_fork: bool = True) -> bool:
        """Compose privilege bypass: allowlisted repo AND a same-repo PR.

        A fork PR's code is never trusted, even on an allowlisted base
        repo (H4); an unknown origin (the default) counts as a fork.
        """
        return bool(
            not is_fork
            and repo_full_name
            and repo_full_name.strip().lower()
            in self._settings.compose_trusted_repos_set
        )

    @staticmethod
    def _compose_cmd(
        project: str, files: list[Path], env_file: Path | None
    ) -> list[str]:
        cmd = ["docker", "compose", "-p", project]
        if env_file is not None:
            # Explicit (backend-written) env file: the checkout's own .env
            # never sets COMPOSE_*/DOCKER_* for the CLI (plan §1.7).
            cmd += ["--env-file", str(env_file)]
        for path in files:
            cmd += ["-f", str(path)]
        return cmd

    def _run_compose(
        self,
        cmd: list[str],
        cwd: Path,
        timeout: int,
        what: str,
        *,
        builder: str | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        """Run a compose subcommand with the minimal env; raise
        DockerServiceError carrying the raw output for the log tail."""
        try:
            return subprocess.run(
                cmd,
                cwd=cwd,
                check=True,
                capture_output=True,
                timeout=timeout,
                env=_subprocess_env(self._settings, builder=builder),
            )
        except subprocess.TimeoutExpired as exc:
            raise DockerServiceError(
                f"{what} timed out after {timeout}s",
                output=(exc.stdout or b"") + (exc.stderr or b""),
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise DockerServiceError(
                f"{what} failed (exit {exc.returncode})",
                output=(exc.stdout or b"") + (exc.stderr or b""),
            ) from exc
        except OSError as exc:
            raise DockerServiceError(f"{what} could not run: {exc}") from exc

    def normalize_compose(
        self,
        project: str,
        compose_file: Path,
        checkout: Path,
        env_file: Path | None = None,
    ) -> dict[str, Any]:
        """``docker compose config --format json`` for the user's file."""
        result = self._run_compose(
            [*self._compose_cmd(project, [compose_file], env_file),
             "config", "--format", "json"],
            checkout,
            COMPOSE_CONFIG_TIMEOUT,
            "docker compose config",
        )
        try:
            model = json.loads(result.stdout.decode(errors="replace") or "null")
        except ValueError as exc:
            raise DockerServiceError(
                "docker compose config returned invalid JSON",
                output=result.stdout,
            ) from exc
        if not isinstance(model, dict):
            raise DockerServiceError("docker compose config returned no project")
        return model

    def _prepare_compose_sync(
        self,
        checkout: Path,
        project: str,
        repo_full_name: str,
        env_file: Path | None = None,
        is_fork: bool = True,
    ) -> tuple[Path, dict[str, Any]]:
        """Resolve + police the compose project. Runs in thread pool.

        Pass 1 (raw YAML) rejects ``include``/cross-file ``extends`` etc.
        before Compose resolves anything; pass 2 is the allowlist over the
        normalized model. Trusted repos skip both, but only for same-repo
        PRs (H4). Either way the project may define at most
        ``EPHEMERAL_MAX_SERVICES`` services (L3) and exactly one service
        must carry ``ephemeral.web=true``.
        """
        compose_file = resolve_compose_file(checkout, self._settings.default_port)
        trusted = self._is_trusted(repo_full_name, is_fork)
        if not trusted:
            self._enforce_compose_privilege_policy(
                compose_file, repo_full_name, is_fork
            )
        model = self.normalize_compose(project, compose_file, checkout, env_file)
        services = model.get("services")
        cap = self._settings.max_services
        if cap > 0 and isinstance(services, dict) and len(services) > cap:
            raise DockerServiceError(
                f"Compose project rejected: it defines {len(services)} services, "
                f"more than this server allows (EPHEMERAL_MAX_SERVICES={cap})"
            )
        if trusted:
            logger.info(
                "Compose policy skipped: %s is on the trusted repo allowlist",
                repo_full_name,
            )
        else:
            violations = normalized_policy_violations(
                model, checkout, self._settings
            )
            if violations:
                raise DockerServiceError(
                    "Compose project rejected by the preview policy: "
                    + "; ".join(violations)
                )
        web_service_name(model)
        return compose_file, model

    async def prepare_compose(
        self,
        checkout: Path,
        project: str,
        repo_full_name: str,
        env_file: Path | None = None,
        *,
        is_fork: bool = True,
    ) -> tuple[Path, dict[str, Any]]:
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(),
            partial(
                self._prepare_compose_sync,
                checkout,
                project,
                repo_full_name,
                env_file,
                is_fork,
            ),
        )

    # --- Isolated builders (H2/H3) -------------------------------------

    def _ensure_build_network_sync(self) -> None:
        """Create (or verify) the guarded ``ephemeral-build`` bridge.

        Fails closed when a network of that name exists with another
        bridge interface: builds there would bypass the ``eph+`` guard.
        """
        client = self._get_client()
        try:
            network = client.networks.get(BUILD_NETWORK)
        except NotFound:
            network = None
        except DockerException as exc:
            raise DockerServiceError(f"cannot inspect network {BUILD_NETWORK}: {exc}") from exc
        if network is None:
            try:
                client.networks.create(
                    BUILD_NETWORK,
                    driver="bridge",
                    options={
                        BRIDGE_NAME_OPT: BUILD_BRIDGE,
                        # Builders of different repos cannot talk to each other.
                        "com.docker.network.bridge.enable_icc": "false",
                    },
                    labels={"ephemeral.managed": "true"},
                    check_duplicate=True,
                )
                logger.info("Created build network %s (%s)", BUILD_NETWORK, BUILD_BRIDGE)
                return
            except DockerException as exc:
                if "already exists" not in str(exc).lower():
                    raise DockerServiceError(
                        f"cannot create build network {BUILD_NETWORK}: {exc}"
                    ) from exc
                network = client.networks.get(BUILD_NETWORK)
        attrs = getattr(network, "attrs", None) or {}
        options = attrs.get("Options") or {}
        if (
            attrs.get("Name") != BUILD_NETWORK
            or attrs.get("Driver") != "bridge"
            or options.get(BRIDGE_NAME_OPT) != BUILD_BRIDGE
        ):
            raise DockerServiceError(
                f"network '{BUILD_NETWORK}' exists but is not the guarded "
                f"'{BUILD_BRIDGE}' bridge; remove it (docker network rm "
                f"{BUILD_NETWORK}) so Ephemeral can recreate it"
            )

    def _buildx(
        self, args: list[str], what: str, *, check: bool = True
    ) -> subprocess.CompletedProcess[bytes] | None:
        """Run ``docker buildx <args>`` with the minimal env.

        ``check=False`` returns None instead of raising on failure.
        """
        try:
            return subprocess.run(
                ["docker", "buildx", *args],
                check=True,
                capture_output=True,
                timeout=BUILDX_TIMEOUT,
                env=_subprocess_env(self._settings),
            )
        except subprocess.TimeoutExpired as exc:
            if not check:
                return None
            raise DockerServiceError(f"{what} timed out after {BUILDX_TIMEOUT}s") from exc
        except subprocess.CalledProcessError as exc:
            if not check:
                return None
            raise DockerServiceError(
                f"{what} failed: {_sanitize_process_output(exc.stderr)}",
                output=(exc.stdout or b"") + (exc.stderr or b""),
            ) from exc
        except OSError as exc:
            if not check:
                return None
            raise DockerServiceError(f"{what} could not run: {exc}") from exc

    def _builder_container(self, name: str) -> Any | None:
        try:
            return self._get_client().containers.get(builder_container_name(name))
        except NotFound:
            return None
        except DockerException as exc:
            raise DockerServiceError(f"cannot inspect builder {name}: {exc}") from exc

    @staticmethod
    def _builder_isolated(container: Any) -> bool:
        """The builder container sits on the build network and nowhere else."""
        attrs = getattr(container, "attrs", None) or {}
        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        mode = (attrs.get("HostConfig") or {}).get("NetworkMode")
        return set(networks) == {BUILD_NETWORK} and mode == BUILD_NETWORK

    def _remove_builder_sync(self, name: str) -> None:
        """Remove a builder: buildx state, container and state volume."""
        self._buildx(["rm", "--force", name], f"docker buildx rm {name}", check=False)
        container_name = builder_container_name(name)
        client = self._get_client()
        try:
            client.containers.get(container_name).remove(force=True, v=True)
        except NotFound:
            pass
        except DockerException as exc:
            raise DockerServiceError(f"cannot remove builder {name}: {exc}") from exc
        try:
            client.volumes.get(f"{container_name}_state").remove(force=True)
        except NotFound:
            pass
        except DockerException:
            logger.warning("Could not remove the state volume of builder %s", name, exc_info=True)

    def _builder_create_args(self, name: str) -> list[str]:
        settings = self._settings
        args = [
            "create", "--name", name, "--driver", "docker-container",
            "--driver-opt", f"network={BUILD_NETWORK}",
            "--driver-opt", "default-load=true",
        ]
        if settings.buildkit_image.strip():
            args += ["--driver-opt", f"image={settings.buildkit_image.strip()}"]
        if settings.builder_memory.strip():
            args += ["--driver-opt", f"memory={settings.builder_memory.strip()}"]
        cpus = _as_float(settings.builder_cpus)
        if cpus and cpus > 0:
            args += [
                "--driver-opt", "cpu-period=100000",
                "--driver-opt", f"cpu-quota={int(cpus * 100000)}",
            ]
        return [*args, "--bootstrap"]

    def _ensure_builder_sync(self, repo_full_name: str) -> str | None:
        """The isolated builder for ``repo_full_name``, created on demand.

        Returns its name, or None in ``EPHEMERAL_BUILDER=daemon`` mode.
        Idempotent and restart-safe: buildx keeps builder state in the
        backend's ephemeral HOME while the builder container outlives a
        backend restart, so missing state is re-created with the same
        name (bootstrap adopts the running container). A container that is
        not on the build network alone is removed and re-created.
        """
        if self._settings.builder_mode == "daemon":
            logger.warning(
                "EPHEMERAL_BUILDER=daemon: building %s with the daemon's "
                "embedded BuildKit; build-time fetches are NOT filtered by "
                "the egress guard and build caches are shared across repos",
                repo_full_name,
            )
            return None
        name = builder_name(repo_full_name)
        with _BUILDER_LOCK:
            self._ensure_build_network_sync()
            container = self._builder_container(name)
            if container is not None and not self._builder_isolated(container):
                logger.warning(
                    "Builder %s is not isolated on %s; re-creating it",
                    name, BUILD_NETWORK,
                )
                self._remove_builder_sync(name)
                container = None
            known = self._buildx(
                ["inspect", name], f"docker buildx inspect {name}", check=False
            ) is not None
            if not known:
                self._buildx(self._builder_create_args(name), f"docker buildx create {name}")
                logger.info("Builder %s ready on %s", name, BUILD_NETWORK)
            elif container is None:
                self._buildx(
                    ["inspect", "--bootstrap", name], f"docker buildx bootstrap {name}"
                )
            container = self._builder_container(name)
            if container is None or not self._builder_isolated(container):
                raise DockerServiceError(
                    f"builder {name} is not running on the guarded {BUILD_NETWORK} "
                    "network; preview not built"
                )
        return name

    async def ensure_builder(self, repo_full_name: str) -> str | None:
        """See ``_ensure_builder_sync``."""
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), self._ensure_builder_sync, repo_full_name
        )

    def _gc_builders_sync(self, live_repos: set[str], keep_gb: float) -> list[str]:
        """Remove builders whose repo has no live preview; prune the rest.

        ``live_repos`` are lowercase ``owner/repo`` names with containers,
        building/running rows or queued jobs. Returns removed builder names.
        """
        live = {builder_name(repo) for repo in live_repos}
        client = self._get_client()
        try:
            containers = client.containers.list(
                all=True, filters={"name": f"{BUILDX_CONTAINER_PREFIX}{BUILDER_PREFIX}"}
            )
        except DockerException as exc:
            raise DockerServiceError(f"cannot list builders: {exc}") from exc
        removed: list[str] = []
        with _BUILDER_LOCK:
            for container in containers:
                cname = str(getattr(container, "name", "") or "")
                if not (
                    cname.startswith(BUILDX_CONTAINER_PREFIX + BUILDER_PREFIX)
                    and cname.endswith("0")
                ):
                    continue
                name = cname[len(BUILDX_CONTAINER_PREFIX):-1]
                if name in live:
                    try:
                        container.exec_run(
                            ["buildctl", "prune", "--keep-storage", str(int(keep_gb * 1024))]
                        )
                    except Exception:  # noqa: BLE001 - best-effort prune
                        logger.warning("Build cache prune failed for %s", name, exc_info=True)
                    continue
                try:
                    self._remove_builder_sync(name)
                except DockerServiceError:
                    logger.warning("Could not remove idle builder %s", name, exc_info=True)
                    continue
                removed.append(name)
                logger.info("Removed idle builder %s", name)
        return removed

    async def gc_builders(self, live_repos: set[str], keep_gb: float) -> list[str]:
        """See ``_gc_builders_sync``."""
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), self._gc_builders_sync, set(live_repos), keep_gb
        )

    # --- build / stage / up ---------------------------------------------

    def _compose_build_sync(
        self,
        project: str,
        files: list[Path],
        cwd: Path,
        env_file: Path | None,
        builder: str | None = None,
    ) -> None:
        cmd = [*self._compose_cmd(project, files, env_file), "build", "--pull"]
        if builder:
            # Explicit flag AND env: a compose that ignored either would
            # fail loudly instead of silently using the daemon builder.
            cmd += ["--builder", builder]
        self._run_compose(
            cmd, cwd, COMPOSE_BUILD_TIMEOUT, "docker compose build", builder=builder
        )

    async def compose_build(
        self,
        project: str,
        files: list[Path],
        cwd: Path,
        env_file: Path | None = None,
        builder: str | None = None,
    ) -> None:
        """Build every service image (``--pull``, on ``builder`` when set).
        A failure leaves running containers of the previous good build
        untouched (R9)."""
        await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(),
            partial(self._compose_build_sync, project, files, cwd, env_file, builder),
        )

    def _image_labels_sync(self, ref: str) -> dict[str, str]:
        try:
            image = self._get_client().images.get(ref)
        except NotFound as exc:
            raise DockerServiceError(f"image {ref!r} is not available") from exc
        except DockerException as exc:
            raise DockerServiceError(f"cannot inspect image {ref!r}: {exc}") from exc
        config = (getattr(image, "attrs", None) or {}).get("Config") or {}
        return {str(k): str(v) for k, v in (config.get("Labels") or {}).items()}

    def _compose_stage_sync(
        self,
        project: str,
        files: list[Path],
        cwd: Path,
        env_file: Path | None,
        model: dict[str, Any],
        expected: dict[str, dict[str, str]],
    ) -> None:
        """Pull non-built images, then vet every image's labels (H1).

        Runs before any container is touched, so a refused revision
        leaves the previous preview serving.
        """
        services = model.get("services") or {}
        if any(
            isinstance(s, dict) and s.get("build") is None for s in services.values()
        ):
            self._run_compose(
                [*self._compose_cmd(project, files, env_file), "pull", "--ignore-buildable"],
                cwd,
                COMPOSE_TIMEOUT,
                "docker compose pull",
            )
        violations: list[str] = []
        for name in sorted(services, key=str):
            service = services[name] if isinstance(services[name], dict) else {}
            ref = (
                built_image_name(project, str(name))
                if service.get("build") is not None
                else str(service.get("image") or "")
            )
            if not ref:
                raise DockerServiceError(f"service '{name}' has neither build nor image")
            effective = {
                **self._image_labels_sync(ref),
                **_service_labels(service),
                **expected.get(str(name), {}),
            }
            violations += label_policy_violations(
                str(name), effective, expected.get(str(name), {})
            )
        if violations:
            raise LabelPolicyError(
                "preview refused by the label policy: " + "; ".join(violations)
            )

    async def compose_stage(
        self,
        project: str,
        files: list[Path],
        cwd: Path,
        env_file: Path | None,
        *,
        model: dict[str, Any],
        expected: dict[str, dict[str, str]],
    ) -> None:
        """See ``_compose_stage_sync``."""
        await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(),
            partial(self._compose_stage_sync, project, files, cwd, env_file, model, expected),
        )

    def _verify_container_labels_sync(
        self, project: str, expected: dict[str, dict[str, str]]
    ) -> list[str]:
        """Label-policy violations of the project's created containers."""
        client = self._get_client()
        try:
            containers = client.containers.list(
                all=True, filters={"label": [f"com.docker.compose.project={project}"]}
            )
        except DockerException as exc:
            raise DockerServiceError(f"cannot list containers of {project}: {exc}") from exc
        violations: list[str] = []
        seen: set[str] = set()
        for container in containers:
            attrs = getattr(container, "attrs", None) or {}
            labels = (attrs.get("Config") or {}).get("Labels") or {}
            service = str(labels.get("com.docker.compose.service") or "")
            if service not in expected:
                violations.append(
                    f"container {getattr(container, 'name', '?')} belongs to no "
                    "service of this revision"
                )
                continue
            seen.add(service)
            violations += label_policy_violations(service, labels, expected[service])
        for service in sorted(set(expected) - seen):
            violations.append(f"service '{service}' has no container")
        return violations

    def _compose_up_sync(
        self,
        project: str,
        files: list[Path],
        cwd: Path,
        env_file: Path | None,
        expected: dict[str, dict[str, str]],
    ) -> None:
        """Create, verify labels, then start (H1).

        ``up --no-start`` creates every container from the images vetted
        by ``compose_stage`` (no pull, no build); their effective labels
        are checked against the server's before anything starts, since
        Traefik reads labels of every container it can see. On a
        violation the project is taken down and the preview fails. The
        second ``up`` neither pulls nor recreates: it starts exactly the
        containers that were checked.
        """
        wait = int(self._settings.preview_ready_timeout)
        base = self._compose_cmd(project, files, env_file)
        self._run_compose(
            [*base, "up", "--no-start", "--no-build", "--pull", "never", "--remove-orphans"],
            cwd,
            COMPOSE_TIMEOUT,
            "docker compose up --no-start",
        )
        violations = self._verify_container_labels_sync(project, expected)
        if violations:
            try:
                self.compose_down(project)
            except DockerServiceError:
                logger.warning("compose down after a label refusal failed", exc_info=True)
            raise LabelPolicyError(
                "preview refused by the label policy: " + "; ".join(violations)
            )
        self._run_compose(
            [
                *base, "up", "-d", "--no-build", "--no-recreate", "--pull", "never",
                "--remove-orphans", "--wait", "--wait-timeout", str(wait),
            ],
            cwd,
            wait + COMPOSE_UP_MARGIN,
            "docker compose up",
        )

    async def compose_up_wait(
        self,
        project: str,
        files: list[Path],
        cwd: Path,
        env_file: Path | None = None,
        *,
        expected: dict[str, dict[str, str]],
    ) -> None:
        """Create + label check + ``up -d --wait`` (see ``_compose_up_sync``):
        replaces changed containers in place (upsert) and waits for
        running/healthy."""
        await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(),
            partial(self._compose_up_sync, project, files, cwd, env_file, expected),
        )

    async def wait_ready(self, hostname: str, timeout: float | None = None) -> None:
        """HTTP probe through Traefik until the preview answers (< 500).

        Traefik's own "404 page not found" (router not loaded yet) does
        not count as ready.
        """
        timeout = float(
            self._settings.preview_ready_timeout if timeout is None else timeout
        )
        url = self._settings.traefik_internal_url.rstrip("/") + "/"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last = "no response"
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
            while True:
                try:
                    response = await client.get(url, headers={"Host": hostname})
                    traefik_404 = (
                        response.status_code == 404
                        and response.text.strip() == _TRAEFIK_NOT_FOUND
                    )
                    if response.status_code < 500 and not traefik_404:
                        logger.info(
                            "Preview %s ready (HTTP %d)", hostname, response.status_code
                        )
                        return
                    last = f"HTTP {response.status_code}"
                except httpx.HTTPError as exc:
                    last = type(exc).__name__
                if loop.time() >= deadline:
                    raise DockerServiceError(
                        f"preview did not become ready: {last} from {hostname} "
                        f"after {int(timeout)}s"
                    )
                await asyncio.sleep(READY_POLL_INTERVAL)

    # --- PR checkout (B1) ------------------------------------------------

    def _run_git(
        self,
        cmd: list[str],
        env: dict[str, str],
        timeout: int,
        failure: str,
        token: str | None,
    ) -> str:
        try:
            result = subprocess.run(
                cmd, check=True, capture_output=True, timeout=timeout, env=env
            )
        except subprocess.TimeoutExpired as exc:
            raise DockerServiceError(
                f"{failure}: timed out after {timeout}s"
            ) from exc
        except subprocess.CalledProcessError as exc:
            detail = scrub_secrets(_sanitize_process_output(exc.stderr), token)
            raise DockerServiceError(f"{failure}: {detail}") from exc
        except OSError as exc:
            raise DockerServiceError(
                f"{failure}: {scrub_secrets(str(exc), token)}"
            ) from exc
        return result.stdout.decode(errors="replace")

    def _fetch_pr_head_sync(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        commit_sha: str,
        dest: Path,
        token: str | None = None,
    ) -> Path:
        """Fetch ``refs/pull/<n>/head`` from the BASE repo into ``dest``.

        Works for forks (the ref lives in the base repo) and private repos
        (installation token as an env-only ``http.extraHeader``). Raises
        SupersededError when the fetched head is not ``commit_sha``.
        """
        if not commit_sha:
            raise DockerServiceError("Refusing to fetch: event has no head SHA")
        if commit_sha.startswith("-"):
            raise DockerServiceError(
                "Refusing to fetch: commit must not start with '-'"
            )
        for part in (owner, repo):
            if not _GITHUB_NAME_RE.fullmatch(part or ""):
                raise DockerServiceError(
                    f"Refusing to fetch: invalid repository name {part!r}"
                )
        pr = int(pr_number)
        url = (
            f"{self._settings.github_git_base_url.rstrip('/')}/{owner}/{repo}.git"
        )
        env = {**_subprocess_env(self._settings), "GIT_CONFIG_NOSYSTEM": "1"}
        fetch_env = {**env, **git_auth_env(token)} if token else env
        dest = Path(dest)
        git_dir = ["git", "-C", str(dest)]
        self._run_git(
            ["git", "init", "-q", str(dest)], env, GIT_STEP_TIMEOUT,
            "Failed to initialize checkout", token,
        )
        self._run_git(
            [*git_dir, "fetch", "--depth=1", "--no-tags", url,
             f"+refs/pull/{pr}/head:{PR_REF}"],
            fetch_env, FETCH_TIMEOUT, f"Failed to fetch refs/pull/{pr}/head", token,
        )
        head = self._run_git(
            [*git_dir, "rev-parse", PR_REF], env, GIT_STEP_TIMEOUT,
            "Failed to resolve fetched PR head", token,
        ).strip().lower()
        if head != commit_sha.strip().lower():
            raise SupersededError(commit_sha, head)
        self._run_git(
            [*git_dir, "-c", "advice.detachedHead=false", "checkout", "-q",
             "--detach", PR_REF],
            env, GIT_STEP_TIMEOUT, f"Failed to checkout {commit_sha[:12]}", token,
        )
        return dest

    async def fetch_pr_head(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        commit_sha: str,
        dest: Path,
        token: str | None = None,
    ) -> Path:
        """Fetch + verify + checkout the PR head (see ``_fetch_pr_head_sync``)."""
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(),
            partial(
                self._fetch_pr_head_sync,
                owner, repo, pr_number, commit_sha, dest, token,
            ),
        )


    def _stop_container_sync(self, container_id: str) -> None:
        """Stop and remove a preview container. Runs in thread pool.

        Refuses containers lacking the ``ephemeral.preview=true`` label so
        a tampered DB row cannot point teardown at traefik/the backend.
        After removal, the preview image is removed best-effort.
        """
        client = self._get_client()
        try:
            container = client.containers.get(container_id)
            labels = getattr(container, "labels", None) or {}
            if not isinstance(labels, dict) or (
                labels.get("ephemeral.preview") != "true"
            ):
                logger.warning(
                    "Refusing to remove non-preview container %s",
                    container_id[:12],
                )
                raise DockerServiceError(
                    f"refusing to remove non-preview container {container_id[:12]}"
                )
            image_tags = self._preview_image_tags(container)
            container.stop(timeout=10)
            container.remove(force=True)
            logger.info("Stopped and removed container %s", container_id[:12])
        except NotFound:
            logger.warning("Container %s not found, already removed", container_id[:12])
            return
        except DockerException as exc:
            raise DockerServiceError(
                f"Failed to stop container: {exc}"
            ) from exc
        for tag in image_tags:
            try:
                client.images.remove(tag)
                logger.info("Removed preview image %s", tag)
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                logger.info("Preview image %s not removed: %s", tag, exc)

    def _remove_owned_container_sync(
        self, container: Any, repo_full_name: str, pr_number: int
    ) -> bool:
        """Stop/remove ``container`` iff its labels prove it belongs to this
        (repo, PR) preview: ``ephemeral.managed=true`` plus matching
        ``ephemeral.repo``/``ephemeral.pr`` (plan §1.2). Runs in thread
        pool. Returns False (and touches nothing) otherwise."""
        labels = getattr(container, "labels", None) or {}
        owned = isinstance(labels, dict) and (
            labels.get("ephemeral.managed") == "true"
            and labels.get("ephemeral.repo") == repo_full_name.strip().lower()
            and labels.get("ephemeral.pr") == str(pr_number)
        )
        if not owned:
            logger.warning(
                "Refusing to remove container %s: ownership labels do not "
                "match repo=%s pr=%d",
                str(getattr(container, "id", ""))[:12],
                repo_full_name,
                pr_number,
            )
            return False
        try:
            container.stop(timeout=10)
            container.remove(force=True, v=True)
        except NotFound:
            return False
        except DockerException as exc:
            raise DockerServiceError(f"Failed to remove container: {exc}") from exc
        return True

    @staticmethod
    def _preview_image_tags(container: Any) -> list[str]:
        """Return ``ephemeral-preview:`` tags of the container's image."""
        try:
            tags = container.image.tags or []
        except Exception:  # noqa: BLE001 - image metadata is optional
            return []
        return [
            t for t in tags
            if isinstance(t, str) and t.startswith("ephemeral-preview:")
        ]

    async def stop_container(self, container_id: str) -> None:
        """Stop and remove a preview container."""
        await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), self._stop_container_sync, container_id
        )

    async def sweep_stale_images(self, max_age_days: int = 3) -> list[str]:
        """Delete ``ephemeral``-prefixed images older than the cutoff.

        Every synchronize mints a new SHA-tagged image and teardown never
        removed them, so disk usage grows monotonically. Best-effort at
        startup: individual failures are logged and skipped, daemon
        absence yields an empty result.
        """

        def _sweep() -> list[str]:
            client = self._get_client()
            cutoff = time.time() - max_age_days * 24 * 3600
            removed: list[str] = []
            for image in client.images.list():
                tags = [
                    tag
                    for tag in (image.tags or [])
                    if tag.rsplit("/", 1)[-1].startswith(
                        _SWEEPABLE_IMAGE_PREFIXES
                    )
                ]
                if not tags:
                    continue  # unrelated image (or dangling, unattributable)
                created = _parse_image_created((image.attrs or {}).get("Created"))
                if created is None:
                    logger.debug(
                        "Skipping image %s: unparseable Created attr", tags
                    )
                    continue
                if created > cutoff:
                    continue
                for tag in tags:
                    try:
                        client.images.remove(tag, force=True)
                        removed.append(tag)
                        logger.info(
                            "Swept stale preview image %s (age %.1f days)",
                            tag,
                            (time.time() - created) / 86400,
                        )
                    except Exception:  # noqa: BLE001 - best-effort per image
                        logger.warning(
                            "Failed to remove stale image %s",
                            tag,
                            exc_info=True,
                        )
            return removed

        try:
            return await asyncio.get_running_loop().run_in_executor(
                get_docker_executor(), _sweep
            )
        except (DockerServiceError, DockerException) as exc:
            logger.warning(
                "Stale image sweep skipped: %s", exc, exc_info=True
            )
            return []

    async def list_preview_containers(self) -> list[dict[str, Any]]:
        """List all active preview containers."""
        def _list() -> list[dict[str, Any]]:
            client = self._get_client()
            containers = client.containers.list(
                filters={"label": ["ephemeral.preview=true"]}
            )
            return [
                {
                    "id": c.id,
                    "name": c.name,
                    "status": c.status,
                    "image": c.image.tags[0] if c.image.tags else "unknown",
                }
                for c in containers
            ]

        return await asyncio.get_running_loop().run_in_executor(get_docker_executor(), _list)

    # --- DB state tracking methods ---

    async def create_preview_record(
        self,
        pr_number: int,
        repo: str,
        branch: str,
        commit_sha: str,
        container_id: str | None = None,
        image_tag: str | None = None,
        preview_url: str | None = None,
        stack: bool = False,
        status: str = "running",
    ) -> PreviewEnvironment:
        """Save a new preview environment record to the database."""
        record = PreviewEnvironment(
            pr_number=pr_number,
            repository=repo,
            branch=branch,
            commit_sha=commit_sha,
            container_id=container_id,
            image_tag=image_tag,
            url=preview_url,
            stack=stack,
            status=status,
        )
        self._db.add(record)
        await self._db.flush()
        logger.info(
            "Created DB record for preview pr=%d repo=%s", pr_number, repo
        )
        return record

    async def update_preview_status(
        self, pr_number: int, repo: str, status: str
    ) -> PreviewEnvironment | None:
        """Update the status of a preview environment."""
        stmt = select(PreviewEnvironment).where(
            PreviewEnvironment.pr_number == pr_number,
            PreviewEnvironment.repository == repo,
        )
        result = await self._db.execute(stmt)
        record = result.scalar_one_or_none()
        if record:
            record.status = status
            await self._db.flush()
            logger.info(
                "Updated preview status pr=%d repo=%s status=%s",
                pr_number,
                repo,
                status,
            )
        return record

    async def get_preview_by_pr(
        self, pr_number: int, repo: str
    ) -> PreviewEnvironment | None:
        """Look up a preview environment by PR number and repo."""
        stmt = select(PreviewEnvironment).where(
            PreviewEnvironment.pr_number == pr_number,
            PreviewEnvironment.repository == repo,
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def delete_preview_record(
        self, pr_number: int, repo: str
    ) -> None:
        """Delete a preview environment record from the database."""
        stmt = select(PreviewEnvironment).where(
            PreviewEnvironment.pr_number == pr_number,
            PreviewEnvironment.repository == repo,
        )
        result = await self._db.execute(stmt)
        record = result.scalar_one_or_none()
        if record:
            await self._db.delete(record)
            await self._db.flush()
            logger.info(
                "Deleted DB record for preview pr=%d repo=%s", pr_number, repo
            )

    async def upsert_preview_record(
        self,
        pr_number: int,
        repo: str,
        *,
        branch: str,
        commit_sha: str,
        status: str,
        container_id: str | None = None,
        image_tag: str | None = None,
        preview_url: str | None = None,
        stack: bool = False,
    ) -> PreviewEnvironment:
        """Create the (repo, pr) row or overwrite the existing one.

        (repository, pr_number) is unique, so a create attempt reuses the
        row left by an earlier attempt (``failed``/stale ``building``)
        instead of inserting a duplicate.
        """
        record = await self.get_preview_by_pr(pr_number, repo)
        if record is None:
            return await self.create_preview_record(
                pr_number=pr_number,
                repo=repo,
                branch=branch,
                commit_sha=commit_sha,
                container_id=container_id,
                image_tag=image_tag,
                preview_url=preview_url,
                stack=stack,
                status=status,
            )
        record.branch = branch
        record.commit_sha = commit_sha
        record.status = status
        record.container_id = container_id
        record.image_tag = image_tag
        record.url = preview_url
        record.stack = stack
        await self._db.flush()
        logger.info(
            "Updated DB record for preview pr=%d repo=%s status=%s",
            pr_number,
            repo,
            status,
        )
        return record

    async def count_active_previews(self, *, exclude_id: str | None = None) -> int:
        """Rows occupying a preview slot (building/running), for MAX_PREVIEWS."""
        stmt = (
            select(func.count())
            .select_from(PreviewEnvironment)
            .where(PreviewEnvironment.status.in_(ACTIVE_STATUSES))
        )
        if exclude_id is not None:
            stmt = stmt.where(PreviewEnvironment.id != exclude_id)
        return int((await self._db.execute(stmt)).scalar_one())

    async def list_preview_records(self) -> list[PreviewEnvironment]:
        """Return every tracked preview row (small table; callers filter)."""
        result = await self._db.execute(select(PreviewEnvironment))
        return list(result.scalars().all())

    def _labeled_preview_containers(self, repo_full_name: str, *extra: str) -> list[Any]:
        """Containers (running or not) carrying Ephemeral ownership labels
        for ``repo_full_name``. Runs in thread pool."""
        client = self._get_client()
        filters = [
            "ephemeral.managed=true",
            f"ephemeral.repo={repo_full_name.strip().lower()}",
            *extra,
        ]
        try:
            return client.containers.list(all=True, filters={"label": filters})
        except DockerException as exc:
            raise DockerServiceError(
                f"Failed to list labeled previews: {exc}"
            ) from exc

    async def remove_labeled_previews(
        self, repo_full_name: str, pr_number: int
    ) -> int:
        """Stop/remove every container labeled as this (repo, PR)'s preview.

        Teardown fallback when no DB row exists (e.g. the row was lost to a
        crash or a failed commit): containers are matched on
        ``ephemeral.managed=true`` + ``ephemeral.repo`` + ``ephemeral.pr``,
        never on name, so another repo's preview can never be touched.
        Returns the number of containers removed; per-container failures
        are logged and skipped.
        """

        def _remove() -> int:
            removed = 0
            containers = self._labeled_preview_containers(
                repo_full_name, f"ephemeral.pr={pr_number}"
            )
            projects = {
                str(labels["com.docker.compose.project"])
                for c in containers
                if isinstance(labels := getattr(c, "labels", None) or {}, dict)
                and labels.get("com.docker.compose.project")
            }
            for project in sorted(projects):
                self._detach_traefik_sync(project)
            for container in containers:
                try:
                    if self._remove_owned_container_sync(
                        container, repo_full_name, pr_number
                    ):
                        removed += 1
                except DockerServiceError:
                    logger.warning(
                        "Failed to remove labeled preview container %s "
                        "(repo=%s pr=%d)",
                        str(container.id)[:12],
                        repo_full_name,
                        pr_number,
                        exc_info=True,
                    )
            if removed:
                logger.info(
                    "Removed %d labeled preview container(s) for repo=%s pr=%d",
                    removed,
                    repo_full_name,
                    pr_number,
                )
            return removed

        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), _remove
        )

    async def labeled_pr_numbers(self, repo_full_name: str) -> set[int]:
        """PR numbers that have labeled preview containers for a repo."""

        def _collect() -> set[int]:
            numbers: set[int] = set()
            for container in self._labeled_preview_containers(repo_full_name):
                raw = (container.labels or {}).get("ephemeral.pr", "")
                if raw.isdigit():
                    numbers.add(int(raw))
            return numbers

        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), _collect
        )

    # --- Reconciler support (C2) ----------------------------------------

    async def list_managed_containers(self) -> list[dict[str, Any]]:
        """Every ``ephemeral.managed=true`` container (all states).

        Returns ``{"id", "repo", "pr", "project", "status"}`` dicts with
        ``repo`` lowercased (the label contract) and ``pr`` an int, or
        None when the label is missing/garbled. Raises
        DockerServiceError when the daemon cannot be listed, so callers
        never mistake "daemon down" for "no containers".
        """

        def _list() -> list[dict[str, Any]]:
            client = self._get_client()
            try:
                containers = client.containers.list(
                    all=True, filters={"label": ["ephemeral.managed=true"]}
                )
            except DockerException as exc:
                raise DockerServiceError(
                    f"Failed to list managed containers: {exc}"
                ) from exc
            out: list[dict[str, Any]] = []
            for container in containers:
                labels = container.labels or {}
                raw_pr = str(labels.get("ephemeral.pr", ""))
                out.append(
                    {
                        "id": container.id,
                        "repo": str(labels.get("ephemeral.repo", "")).strip().lower(),
                        "pr": int(raw_pr) if raw_pr.isdigit() else None,
                        "project": labels.get("com.docker.compose.project"),
                        "status": container.status,
                    }
                )
            return out

        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), _list
        )

    def _prune_build_cache_sync(self, keep_gb: float) -> None:
        cmd = [
            "docker",
            "builder",
            "prune",
            "-f",
            "--keep-storage",
            f"{keep_gb:g}GB",
        ]
        try:
            subprocess.run(
                cmd,
                check=True,
                capture_output=True,
                timeout=BUILDER_PRUNE_TIMEOUT,
                env=_subprocess_env(self._settings),
            )
        except subprocess.TimeoutExpired as exc:
            raise DockerServiceError(
                f"docker builder prune timed out after {BUILDER_PRUNE_TIMEOUT}s"
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise DockerServiceError(
                f"docker builder prune failed: "
                f"{_sanitize_process_output(exc.stderr)}"
            ) from exc
        except OSError as exc:
            raise DockerServiceError(f"docker builder prune could not run: {exc}") from exc

    async def prune_build_cache(self, keep_gb: float) -> None:
        """``docker builder prune -f --keep-storage <keep_gb>GB``."""
        await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), self._prune_build_cache_sync, keep_gb
        )

"""Docker container management service.

Handles building preview images from PR branches,
starting/stopping preview containers, managing Traefik labels
for dynamic routing, and cleanup of expired environments.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import posixpath
import re
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

import docker
import yaml
from docker.errors import DockerException, NotFound
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import PreviewEnvironment

logger = logging.getLogger(__name__)

# Shared proxy network: previews attach here so Traefik (also on this
# network) can route them. The name must match the explicit ``name:`` in
# the root docker-compose.yml and providers.docker.network in
# traefik/traefik.yml — Compose would otherwise create a per-project
# prefixed network Traefik has no interface on.
NETWORK_NAME = "ephemeral-proxy"
# Control-plane network: the backend container and Postgres only.
# Preview containers are never attached to it (attach_traefik strips it),
# so PR workloads cannot reach the state DB or the orchestrator.
CONTROL_NETWORK_NAME = "ephemeral-control"
# Image repo-name prefixes owned by this service: per-SHA single-image
# builds (ephemeral-preview:<sha>) and compose-built stack images
# (<project>-<service> where project = ephemeral-pr-<n>-<repo>). Only
# these are ever force-deleted by the stale sweep.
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


def traefik_labels(
    pr_number: int,
    domain: str,
    port: int,
    scope: str | None = None,
    repo_full_name: str | None = None,
) -> dict[str, str]:
    """Build the per-preview label set (Traefik routing + ownership).

    Router/service names and Host rules are namespaced with ``scope`` so
    concurrent previews of different repos can never collide in Traefik.
    ``ephemeral.managed``/``ephemeral.repo``/``ephemeral.pr`` are the
    ownership labels teardown uses to find previews without a DB row.
    """
    router = (
        f"preview-{scope}-{pr_number}".lower()
        if scope
        else f"preview-{pr_number}"
    )
    labels = {
        "ephemeral.managed": "true",
        "ephemeral.preview": "true",
        "ephemeral.pr": str(pr_number),
    }
    if repo_full_name:
        labels["ephemeral.repo"] = repo_full_name.strip().lower()
    return {
        **labels,
        "traefik.enable": "true",
        f"traefik.http.routers.{router}.rule": (
            f"Host(`{preview_hostname(pr_number, domain, scope)}`)"
        ),
        f"traefik.http.routers.{router}.entrypoints": "web",
        f"traefik.http.services.{router}.loadbalancer.server.port": (
            str(port)
        ),
    }


def find_compose_file(repo_path: Path) -> Path | None:
    """Return the first canonical compose file under repo_path.

    Precedence: compose.yaml > compose.yml > docker-compose.yml.
    """
    for name in COMPOSE_FILES:
        candidate = Path(repo_path) / name
        if candidate.is_file():
            return candidate
    return None


def _volumes_from_mounts(mounts: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Convert container ``Mounts`` into ``containers.run`` volumes kwargs.

    Bind mounts are dropped unconditionally: PR-supplied binds can point
    anywhere on the host (including ``/`` and the docker socket), so only
    named volumes survive the recreate. Compose project internals stay
    intact on the stack's own network.
    """
    volumes: dict[str, Any] = {}
    for mount in mounts or []:
        mount_type = mount.get("Type")
        destination = mount.get("Destination")
        if mount_type == "volume":
            source = mount.get("Name")
        elif mount_type == "bind":
            continue  # never re-bind host paths into preview containers
        else:
            continue
        if not source or not destination:
            continue
        mode = mount.get("Mode") or ("rw" if mount.get("RW", True) else "ro")
        volumes[source] = {"bind": destination, "mode": mode}
    return volumes


def _web_port_from_config(config: dict[str, Any]) -> int | None:
    """Extract the lowest exposed TCP port from container Config."""
    exposed = config.get("ExposedPorts") or {}
    ports = [
        int(match.group(1))
        for key in exposed
        if (match := re.fullmatch(r"(\d+)/tcp", str(key)))
    ]
    return min(ports) if ports else None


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
GIT_TIMEOUT = 300
_URL_CREDENTIALS_RE = re.compile(r"://[^/@\s]+@")


def _subprocess_env(settings: Settings) -> dict[str, str]:
    """Return the complete environment for compose/git subprocesses.

    Only the keys in ``SUBPROCESS_ENV_KEYS``; nothing from the backend's
    own environment leaks through except ``PATH``.
    """
    home = Path(_SUBPROCESS_HOME)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _link_cli_plugins(home)
    return {
        "PATH": os.environ.get("PATH") or _DEFAULT_PATH,
        "HOME": str(home),
        "DOCKER_HOST": settings.docker_host,
        "DOCKER_BUILDKIT": "1",
        "COMPOSE_BAKE": "false",
        "GIT_TERMINAL_PROMPT": "0",
    }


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
    """Base exception for Docker service errors."""


# --- Compose privilege filter (CRITICAL-2, S2, S3) --------------------------
#
# Interim denylist over the raw YAML (the normalized-model allowlist is
# Phase B). Every check fails closed: anything the filter cannot reason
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
        # Only the web container gets its mounts stripped on recreate,
        # so a sidecar would keep e.g. /etc/shadow for the stack's life.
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

    Applies to every service (web and sidecar alike: hardening on
    recreate touches only the web container). Rejected: docker.sock and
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

    async def _ensure_network(self) -> None:
        """Create the shared proxy network if it doesn't exist.

        In the compose deployment the network already exists (the root
        docker-compose.yml declares it with the explicit name); this
        covers host-run backends and standalone setups.
        """
        def _create() -> None:
            client = self._get_client()
            try:
                client.networks.get(NETWORK_NAME)
                logger.debug("Network '%s' already exists", NETWORK_NAME)
            except NotFound:
                client.networks.create(NETWORK_NAME, driver="bridge")
                logger.info("Created network '%s'", NETWORK_NAME)

        await asyncio.get_running_loop().run_in_executor(get_docker_executor(), _create)

    # --- Docker Compose stack support (Phase 4) ---

    def _enforce_compose_privilege_policy(
        self, compose_file: Path, repo_full_name: str | None
    ) -> None:
        """Reject compose files declaring host-privileged constructs.

        Fail-closed: an unparseable file or a repo that is not explicitly
        trusted both end up filtered.
        """
        if repo_full_name and (
            repo_full_name.strip().lower()
            in self._settings.compose_trusted_repos_set
        ):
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

    def has_compose(self, repo_path: Path) -> bool:
        """Return True when the repo contains a canonical compose file."""
        return find_compose_file(repo_path) is not None

    def get_compose_file(self, repo_path: Path) -> Path | None:
        """Return the canonical compose file to use for repo_path."""
        return find_compose_file(repo_path)

    def compose_up(
        self,
        project: str,
        repo_path: Path,
        compose_file: Path | None = None,
        *,
        repo_full_name: str | None = None,
    ) -> list[str]:
        """Bring up a Compose stack. Runs in thread pool.

        Runs ``docker compose -p <project> [-f <file>] up -d --build``
        inside ``repo_path``, then returns the stack's container IDs.

        The compose file is parsed first and rejected unless every
        service stays inside the preview privilege policy. Repos on the
        server-side ``EPHEMERAL_COMPOSE_TRUSTED_REPOS`` allowlist skip
        the filter; unknown repos are never trusted.
        """
        if compose_file is not None:
            self._enforce_compose_privilege_policy(
                compose_file, repo_full_name
            )

        env = _subprocess_env(self._settings)
        cmd_base = ["docker", "compose", "-p", project]
        if compose_file is not None:
            cmd_base += ["-f", str(compose_file)]
        up_cmd = [*cmd_base, "up", "-d", "--build"]
        try:
            subprocess.run(
                up_cmd,
                cwd=repo_path,
                check=True,
                capture_output=True,
                timeout=COMPOSE_TIMEOUT,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise DockerServiceError(
                f"docker compose up for project '{project}' timed out "
                f"after {COMPOSE_TIMEOUT}s"
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise DockerServiceError(
                f"compose up failed for project '{project}': "
                f"{_sanitize_process_output(exc.stderr)}"
            ) from exc

        ps_cmd = [*cmd_base, "ps", "-q"]
        try:
            result = subprocess.run(
                ps_cmd,
                cwd=repo_path,
                check=True,
                capture_output=True,
                timeout=60,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise DockerServiceError(
                f"docker compose ps for project '{project}' timed out"
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise DockerServiceError(
                f"compose ps failed for project '{project}': "
                f"{_sanitize_process_output(exc.stderr)}"
            ) from exc
        container_ids = [
            line.strip()
            for line in result.stdout.decode().splitlines()
            if line.strip()
        ]
        logger.info(
            "Compose project '%s' up with %d containers", project, len(container_ids)
        )
        return container_ids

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
        """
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

    def attach_traefik(
        self,
        container_ids: list[str],
        pr_number: int,
        repo_scope: str | None = None,
        *,
        repo_full_name: str | None = None,
    ) -> str:
        """Attach a Compose stack's web service to Traefik. Runs in thread pool.

        Docker labels cannot be added after container creation, so the
        web-labeled container is inspected, removed, and recreated with the
        identical config plus the per-preview Traefik label set. The
        recreated container is reconnected to every network the original
        belonged to with its original aliases (compose service DNS like
        ``db`` keeps resolving) and its Cmd/Entrypoint/volumes/WorkingDir/
        User are preserved. Bind mounts are never preserved: a PR-declared
        bind can point anywhere on the host filesystem.

        Set label ``ephemeral.harden=false`` on the web service to opt out
        of read_only/user/pids_limit/tmpfs hardening — honored only when
        the owning repo is on the server-side
        ``EPHEMERAL_HARDEN_OPTOUT_REPOS`` allowlist; for everyone else the
        label is ignored (fail-closed) and full hardening applies.
        ``cap_drop ALL`` + ``no-new-privileges`` always apply.

        Returns the preview URL for the PR.
        """
        client = self._get_client()

        web_container = None
        stack_labels: dict[str, str] = {}
        original_name: str | None = None
        web_matches = 0
        for cid in container_ids:
            try:
                container = client.containers.get(cid)
            except NotFound:
                logger.warning("Stack container %s not found, skipping", cid[:12])
                continue
            labels = dict(container.labels or {})
            if labels.get(WEB_LABEL_KEY) == WEB_LABEL_VALUE:
                web_matches += 1
                web_container = container
                stack_labels = labels
                original_name = (container.attrs.get("Name") or "").lstrip("/")

        if web_container is None:
            raise DockerServiceError(
                f"No container with label '{WEB_LABEL_KEY}={WEB_LABEL_VALUE}' "
                f"found in stack for pr={pr_number}"
            )
        if web_matches > 1:
            raise DockerServiceError(
                f"Multiple containers with label "
                f"'{WEB_LABEL_KEY}={WEB_LABEL_VALUE}' found in stack for "
                f"pr={pr_number}; exactly one web service is required"
            )

        attrs = web_container.attrs or {}
        config = attrs.get("Config") or {}
        image = (
            web_container.image.tags[0]
            if getattr(web_container.image, "tags", None)
            else config.get("Image")
        )
        env = list(config.get("Env") or [])
        command = list(config.get("Cmd") or []) or None
        entrypoint = list(config.get("Entrypoint") or []) or None
        working_dir = config.get("WorkingDir") or None
        original_user = config.get("User") or None

        # Capture BEFORE removing: the new container must rejoin every
        # original network so compose service DNS (e.g. host "db") resolves,
        # keeping each network's original aliases. NETWORK_NAME is skipped
        # here; containers.run attaches it directly. CONTROL_NETWORK_NAME is
        # dropped unconditionally: previews must never sit on the control
        # plane, even if the PR's own compose file attached them there. The
        # container-name alias is re-added because the recreated container
        # reuses that name.
        networks_attrs = (
            (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        )
        original_networks: dict[str, list[str]] = {}
        for net_name, net_config in networks_attrs.items():
            if net_name in (NETWORK_NAME, CONTROL_NETWORK_NAME):
                continue
            aliases = [
                alias for alias in ((net_config or {}).get("Aliases") or []) if alias
            ]
            if original_name and original_name not in aliases:
                aliases.append(original_name)
            original_networks[net_name] = aliases

        port = _web_port_from_config(config) or self._settings.default_port

        run_kwargs: dict[str, Any] = {
            "name": original_name,
            "labels": {
                **stack_labels,
                **traefik_labels(
                    pr_number,
                    self._settings.traefik_domain,
                    port,
                    repo_scope,
                    repo_full_name=repo_full_name,
                ),
            },
            "detach": True,
            "network": NETWORK_NAME,
            "environment": env,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
        }

        harden_requested = (
            stack_labels.get(HARDEN_LABEL_KEY, "true").strip().lower()
            != "false"
        )
        repo_allowlisted = bool(
            repo_full_name
            and repo_full_name.strip().lower()
            in self._settings.harden_optout_repos_set
        )
        harden = True
        if not harden_requested:
            if repo_allowlisted:
                logger.info(
                    "Hardening relaxed for pr=%d (repo %s is on the "
                    "harden opt-out allowlist)",
                    pr_number,
                    repo_full_name,
                )
                harden = False
            else:
                logger.warning(
                    "Ignoring ephemeral.harden=false for pr=%d: repo %s "
                    "is not on the server-side harden opt-out allowlist "
                    "(EPHEMERAL_HARDEN_OPTOUT_REPOS)",
                    pr_number,
                    repo_full_name,
                )
        if harden:
            run_kwargs.update(
                read_only=True,
                user=original_user or "1000:1000",
                pids_limit=100,
                tmpfs={"/tmp": "size=64m"},
            )
        elif original_user:
            run_kwargs["user"] = original_user

        if command is not None:
            run_kwargs["command"] = command
        if entrypoint is not None:
            run_kwargs["entrypoint"] = entrypoint
        if working_dir:
            run_kwargs["working_dir"] = working_dir

        volumes = _volumes_from_mounts(attrs.get("Mounts"))
        if volumes:
            run_kwargs["volumes"] = volumes

        try:
            web_container.stop(timeout=10)
            web_container.remove(force=True)
            new_container = client.containers.run(image, **run_kwargs)
        except DockerException as exc:
            raise DockerServiceError(
                f"Failed to attach Traefik to stack for pr={pr_number}: {exc}"
            ) from exc

        for net_name, aliases in original_networks.items():
            try:
                client.networks.get(net_name).connect(
                    new_container,
                    aliases=aliases or None,
                )
            except (NotFound, DockerException) as exc:
                raise DockerServiceError(
                    f"Failed to reconnect recreated web container to network "
                    f"'{net_name}' for pr={pr_number}: {exc}"
                ) from exc

        logger.info(
            "Attached Traefik to stack web container %s (pr=%d)",
            new_container.id[:12],
            pr_number,
        )
        return (
            "https://"
            + preview_hostname(pr_number, self._settings.traefik_domain, repo_scope)
        )

    def _clone_repo_sync(
        self,
        repository: str,
        branch: str,
        commit_sha: str,
        dest: Path,
    ) -> Path:
        """Clone a repo branch at a commit into dest. Runs in thread pool.

        Shells out to ``git`` directly with the minimal subprocess env:
        GitPython always merges ``os.environ`` into the child env, which
        would hand backend secrets to git and anything it spawns.
        """
        if commit_sha.startswith("-") or branch.startswith("-"):
            raise DockerServiceError(
                "Refusing to clone: branch/commit must not start with '-'"
            )
        env = _subprocess_env(self._settings)
        steps = (
            (
                "Failed to clone repository",
                [
                    "git", "clone", "--depth", "1", f"--branch={branch}",
                    "--", repository, str(dest),
                ],
            ),
            (
                f"Failed to checkout commit {commit_sha}",
                ["git", "-C", str(dest), "checkout", "--detach", commit_sha],
            ),
        )
        for failure, cmd in steps:
            try:
                subprocess.run(
                    cmd,
                    check=True,
                    capture_output=True,
                    timeout=GIT_TIMEOUT,
                    env=env,
                )
            except subprocess.TimeoutExpired as exc:
                raise DockerServiceError(
                    f"{failure}: timed out after {GIT_TIMEOUT}s"
                ) from exc
            except subprocess.CalledProcessError as exc:
                detail = _redact_url_credentials(
                    _sanitize_process_output(exc.stderr)
                )
                raise DockerServiceError(f"{failure}: {detail}") from exc
            except OSError as exc:
                raise DockerServiceError(f"{failure}: {exc}") from exc
        return dest

    async def clone_repo(
        self,
        repository: str,
        branch: str,
        commit_sha: str,
        dest: Path,
    ) -> Path:
        """Clone the PR branch at a commit into dest, returning the path."""
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(),
            self._clone_repo_sync,
            repository,
            branch,
            commit_sha,
            dest,
        )

    def _build_image_at(self, repo_path: Path, commit_sha: str) -> str:
        """Build an image from an existing checkout. Runs in thread pool."""
        client = self._get_client()
        image_tag = f"ephemeral-preview:{_safe_tag(commit_sha)}"
        try:
            image, build_logs = client.images.build(
                path=str(repo_path),
                tag=image_tag,
                rm=True,
            )
            for chunk in build_logs:
                if "stream" in chunk:
                    logger.debug("build: %s", chunk["stream"].strip())
            return image_tag
        except DockerException as exc:
            raise DockerServiceError(
                f"Failed to build Docker image: {exc}"
            ) from exc

    def _build_image_sync(
        self,
        repository: str,
        branch: str,
        commit_sha: str,
        repo_path: Path | None = None,
    ) -> str:
        """Build a Docker image, cloning first unless repo_path given.

        Runs in thread pool.
        """
        if repo_path is not None:
            return self._build_image_at(Path(repo_path), commit_sha)

        with tempfile.TemporaryDirectory() as tmpdir:
            clone_dir = Path(tmpdir) / "repo"
            clone_dir = self._clone_repo_sync(repository, branch, commit_sha, clone_dir)
            return self._build_image_at(clone_dir, commit_sha)

    async def build_image(
        self,
        repository: str,
        branch: str,
        commit_sha: str,
        *,
        repo_path: Path | None = None,
    ) -> str:
        """Build a Docker image for a preview environment.

        When ``repo_path`` is given, an existing checkout is used and
        no clone is performed.
        """
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(),
            partial(
                self._build_image_sync,
                repository,
                branch,
                commit_sha,
                repo_path,
            ),
        )

    def _start_container_sync(
        self,
        image: str,
        container_name: str,
        traefik_labels: dict[str, str],
        pr_number: int,
    ) -> str:
        """Start a preview container. Runs in thread pool."""
        client = self._get_client()
        port = self._settings.default_port
        try:
            container = client.containers.run(
                image,
                name=container_name,
                labels=traefik_labels,
                detach=True,
                network=NETWORK_NAME,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                read_only=True,
                user="1000:1000",
                pids_limit=100,
                tmpfs={"/tmp": "size=64m"},
                environment={"PORT": str(port)},
            )
            logger.info(
                "Started container %s (image=%s, pr=%d)",
                container.short_id,
                image,
                pr_number,
            )
            return container.id
        except DockerException as exc:
            raise DockerServiceError(
                f"Failed to start container: {exc}"
            ) from exc

    async def start_container(
        self,
        image: str,
        container_name: str,
        traefik_labels: dict[str, str],
        pr_number: int = 0,
    ) -> str:
        """Start a preview container with Traefik labels."""
        return await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(),
            self._start_container_sync,
            image,
            container_name,
            traefik_labels,
            pr_number,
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
            for container in self._labeled_preview_containers(
                repo_full_name, f"ephemeral.pr={pr_number}"
            ):
                try:
                    self._stop_container_sync(container.id)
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


def _safe_tag(value: str) -> str:
    """Sanitize a string for use as a Docker image tag."""
    return re.sub(r"[^a-zA-Z0-9._-]", "", value)[:64]

#!/usr/bin/env python3
"""Generate the backend settings table in docs/CONFIGURATION.md (PRD W4.7).

Usage: scripts/gen-config-docs.py [--check]

Imports ``app.config`` (with ``backend/`` on ``sys.path``) and renders one
row per ``Settings`` field: its environment variable (plus any legacy
alias), default, how the variable reaches the backend container, and a
description. The table replaces the text between the BEGIN/END markers in
docs/CONFIGURATION.md; everything outside them is hand-maintained.

Descriptions live in ``DESCRIPTIONS`` below (config.py has no
``Field(description=...)``). A field without a description, or a stale
entry for a field that no longer exists, is an error.

``--check`` exits 1 when the file is out of date instead of rewriting it
(backend/tests/test_config_docs.py runs the same comparison in CI).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
DOC_PATH = REPO_ROOT / "docs" / "CONFIGURATION.md"
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"
BACKEND_SERVICE = "ephemeral"
BEGIN = "<!-- BEGIN GENERATED: settings (scripts/gen-config-docs.py) -->"
END = "<!-- END GENERATED: settings -->"

# One sentence or two per Settings field; keep them short, they are table
# cells. Markdown is allowed; "|" is not.
DESCRIPTIONS: dict[str, str] = {
    "app_host": "Bind address of the backend process. The image's `CMD` starts uvicorn on `0.0.0.0` regardless.",
    "app_port": "Port of the backend process. The image's `CMD` starts uvicorn on `8000` regardless.",
    "debug": "Developer conveniences (SQL echo, API docs). Keep off in production.",
    "log_level": "Log level of the `app` loggers: `DEBUG`, `INFO`, `WARNING` or `ERROR`.",
    "log_format": "`text`, or `json` for one JSON object per line.",
    "image_retention_days": "Preview images older than this many days are pruned at startup and by the reconciler.",
    "database_url": "Async SQLAlchemy URL of the state database. Compose builds it from `POSTGRES_PASSWORD`.",
    "github_app_id": "Numeric GitHub App ID, used to mint the App JWT. Written by `ephemeral init`.",
    "github_app_client_id": "GitHub App client ID. Informational; the webhook flow does not need it.",
    "github_app_private_key_path": "Path of the App private key **inside the container**. Compose mounts the host file named by the host-side `GITHUB_APP_PRIVATE_KEY_PATH` here.",
    "github_webhook_secret": "HMAC secret for `X-Hub-Signature-256`. Blank fails closed: `/webhook` answers 503 and the CLI refuses to start.",
    "github_api_base_url": "GitHub REST API root. Change it only for GitHub Enterprise Server or a mock.",
    "github_git_base_url": "Git transport base for PR fetches (`<base>/<owner>/<repo>`). Tests point it at local repos.",
    "docker_host": "Docker daemon the backend drives. Point it at a socket proxy or a remote daemon if you use one.",
    "traefik_domain": "Base domain of preview hostnames (`pr-<n>-<scope>.<domain>`) and the backend's own router host.",
    "default_port": "Port Traefik routes to when the web service has no `ephemeral.port` label and no `expose`. Also the `PORT` given to Dockerfile-only repos.",
    "harden_optout_repos": "Comma-separated `owner/repo` list whose `ephemeral.harden=false` label is honored (writable root filesystem, no `/tmp` tmpfs). Ignored for everyone else.",
    "compose_trusted_repos": "Comma-separated `owner/repo` list whose compose files skip the privilege filter entirely. Only list repos whose every pusher you trust with root on this host.",
    "ingress": "`local` (http), `cloudflare-tunnel` (https at Cloudflare) or `acme` (Traefik + Let's Encrypt). Decides the preview URL scheme and router entrypoints; unknown values fail closed.",
    "acme_email": "Let's Encrypt account email (`acme` ingress). Traefik reads it; the CLI refuses `acme` without it.",
    "preview_basic_auth": "Traefik basicauth users string (`user:$2y$...`, from `htpasswd -nbB`) applied to every preview router. Single-quote it in `.env`. Empty disables preview auth.",
    "allowed_owners": "Comma-separated users/orgs whose repos are built. Empty allows every installation.",
    "allowed_repos": "Comma-separated exact `owner/repo` list. When set it wins over `EPHEMERAL_ALLOWED_OWNERS`.",
    "fork_prs": "Fork PR policy: `deny`, `label` or `allow`. Unknown values mean `deny`.",
    "fork_label": "Label that authorizes a fork build under `label`. Re-verified before every build: the newest add must come from a write/maintain/admin user.",
    "skip_drafts": "Skip draft PRs. Converting to draft destroys the preview; marking ready builds it.",
    "preview_memory": "Memory limit per preview container (`deploy.resources.limits.memory`). A PR may ask for less, never more.",
    "preview_cpus": "CPU limit per preview container. A PR may ask for less, never more.",
    "preview_pids": "Process-count limit per preview container. A PR may ask for less, never more.",
    "preview_ready_timeout": "Seconds allowed for `docker compose up --wait` and for the HTTP readiness probe through Traefik.",
    "traefik_internal_url": "Traefik address the backend probes previews through (with the preview's `Host` header).",
    "traefik_container": "Traefik container the backend connects to each preview's edge network after `up`, and disconnects before teardown.",
    "guard_container": "Egress guard container. It counts as active only while it is running and its healthcheck reports `healthy`.",
    "allow_unguarded": "With an ingress other than `local`, previews are not built while the egress guard is inactive. `true` builds anyway and logs a warning: previews can then reach the LAN, the host and cloud metadata.",
    "builder": "`isolated` (default) builds every preview in a per-repo `docker-container` buildx builder on the guarded `ephemeral-build` bridge (`ephbuild0`), so build-time fetches, base-image pulls and `RUN` steps pass the egress guard and build caches are never shared across repos. `daemon` uses the Docker daemon's embedded BuildKit instead: build-time fetches are then NOT filtered (logged as a warning). Unknown values mean `isolated`.",
    "buildkit_image": "BuildKit image of the isolated builders (pin a version for reproducible builds).",
    "builder_memory": "Memory limit of each isolated builder container. Empty means no limit.",
    "builder_cpus": "CPU limit of each isolated builder container. Empty or `0` means no limit.",
    "max_services": "Most services one preview's compose project may define; larger projects are refused with a PR comment. `0` disables the cap.",
    "backend_image": "Backend image repository (also read by docker-compose.yml). Previews may never reference it, so a PR cannot overwrite the image that runs with the Docker socket.",
    "max_concurrent_builds": "Jobs the worker runs at once, across different PRs. One PR never has two jobs running.",
    "worker_poll_interval": "Seconds between job-queue polls (enqueues also wake the worker immediately).",
    "job_max_attempts": "Attempts for a job that hits an unexpected error (backoff 30 s, 2 min, 10 min) before it is marked `dead`. Build failures are never retried.",
    "max_previews": "Cap on previews that are `building` or `running`. New PRs over the cap are refused with a PR comment; rebuilds of a running preview are never capped. `0` disables the cap.",
    "preview_ttl_hours": "Previews idle this long (no push or other PR activity) are destroyed by the reconciler, with a PR comment. `0` disables the TTL.",
    "min_free_gb": "Builds are refused while the disk under `EPHEMERAL_DISK_GUARD_PATH` has less free space than this (GiB). `0` disables the disk guard.",
    "disk_guard_path": "Path whose filesystem the disk guard checks, inside the backend container. Mount the Docker data root and point this at it to check the real build disk.",
    "build_cache_keep_gb": "The reconciler prunes the BuildKit cache down to this size (GiB).",
    "reconcile_interval": "Seconds between reconciler passes (orphans, TTL, missing containers, Traefik edges, GC). `0` keeps only the startup pass.",
    "run_background_loops": "Run the job worker and the reconciler in this process. Tests and one-off admin commands turn it off.",
}

_VAR_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)")


def load_settings_class() -> Any:
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from app.config import Settings

    return Settings


def env_names(name: str, field: Any) -> list[str]:
    """Environment variable names a field accepts, primary first."""
    alias = field.validation_alias
    choices = getattr(alias, "choices", None)
    if choices:
        return [str(choice) for choice in choices]
    if isinstance(alias, str):
        return [alias]
    return [name.upper()]


def compose_backend_env(compose_path: Path = COMPOSE_PATH) -> dict[str, str]:
    """``KEY -> value`` of the backend service's ``environment`` in compose."""
    import yaml

    document = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
    service = (document.get("services") or {}).get(BACKEND_SERVICE) or {}
    raw = service.get("environment") or {}
    if isinstance(raw, dict):
        return {str(k).upper(): "" if v is None else str(v) for k, v in raw.items()}
    env: dict[str, str] = {}
    for entry in raw:
        key, sep, value = str(entry).partition("=")
        key = key.strip().upper()
        # A value-less entry ("- KEY") passes KEY through from the shell or
        # .env when set, exactly like "${KEY}".
        env[key] = value if sep else "${" + key + "}"
    return env


def source_of(names: list[str], compose_env: dict[str, str]) -> str:
    """How the variable reaches the backend container."""
    for name in names:
        if name.upper() in compose_env:
            refs = set(_VAR_REF.findall(compose_env[name.upper()]))
            return "`.env`" if name.upper() in {r.upper() for r in refs} else "fixed by compose"
    return "override only"


def format_default(value: Any) -> str:
    if isinstance(value, bool):
        return "`true`" if value else "`false`"
    if value == "":
        return "(empty)"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return f"`{value}`"


def render_table(settings_cls: Any | None = None, compose_env: dict[str, str] | None = None) -> str:
    settings_cls = settings_cls or load_settings_class()
    compose_env = compose_backend_env() if compose_env is None else compose_env
    fields = settings_cls.model_fields
    missing = [name for name in fields if not DESCRIPTIONS.get(name, "").strip()]
    if missing:
        raise SystemExit(
            "scripts/gen-config-docs.py: no description for Settings field(s) "
            f"{', '.join(missing)}; add them to DESCRIPTIONS"
        )
    stale = sorted(set(DESCRIPTIONS) - set(fields))
    if stale:
        raise SystemExit(
            "scripts/gen-config-docs.py: DESCRIPTIONS has entries for removed "
            f"field(s) {', '.join(stale)}; delete them"
        )
    lines = [
        BEGIN,
        "",
        "| Variable | Default | Reaches the backend | Description |",
        "|---|---|---|---|",
    ]
    for name, field in fields.items():
        names = env_names(name, field)
        variable = f"`{names[0]}`"
        if len(names) > 1:
            variable += " (also " + ", ".join(f"`{n}`" for n in names[1:]) + ")"
        description = DESCRIPTIONS[name].replace("|", "\\|")
        lines.append(
            f"| {variable} | {format_default(field.default)} | "
            f"{source_of(names, compose_env)} | {description} |"
        )
    lines += ["", END]
    return "\n".join(lines)


def render_document(current: str, table: str) -> str:
    start, end = current.find(BEGIN), current.find(END)
    if start == -1 or end == -1 or end < start:
        raise SystemExit(
            f"{DOC_PATH.relative_to(REPO_ROOT)} lacks the generated-section markers"
        )
    return current[:start] + table + current[end + len(END):]


def main(argv: list[str]) -> int:
    check = "--check" in argv
    current = DOC_PATH.read_text(encoding="utf-8")
    expected = render_document(current, render_table())
    if current == expected:
        print(f"{DOC_PATH.relative_to(REPO_ROOT)} is up to date")
        return 0
    if check:
        print(
            f"{DOC_PATH.relative_to(REPO_ROOT)} is out of date; run scripts/gen-config-docs.py",
            file=sys.stderr,
        )
        return 1
    DOC_PATH.write_text(expected, encoding="utf-8")
    print(f"Updated {DOC_PATH.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

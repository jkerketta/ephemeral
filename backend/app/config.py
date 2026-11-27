"""Application configuration using Pydantic Settings."""

from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app import __version__


def parse_repo_list(raw: str) -> frozenset[str]:
    """Parse a comma-separated ``owner/repo`` allowlist.

    Blank entries and surrounding whitespace are ignored; entries are
    lowercased because GitHub repository names are case-insensitive.
    """
    return frozenset(
        part.strip().lower() for part in raw.split(",") if part.strip()
    )


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        populate_by_name=True,
        # A shared .env also carries compose-only keys and keys retired
        # by upgrades (APP_VERSION before 0.1.0); ignore them instead of
        # refusing to start.
        extra="ignore",
    )

    @property
    def app_version(self) -> str:
        """Release version from ``app.__version__``; deliberately not a
        field, so no environment variable or stale .env can override it."""
        return __version__

    app_host: str = "0.0.0.0"
    app_port: int = 8000

    # Debug mode gates developer conveniences (SQL echo, API docs) that
    # must stay off in production.
    debug: bool = False

    # Application log level / format ("text" or "json") for the ``app``
    # logger hierarchy (uvicorn only configures its own loggers).
    log_level: str = "INFO"
    log_format: str = "text"

    # Preview images older than this are pruned at startup.
    image_retention_days: int = Field(
        default=3,
        validation_alias=AliasChoices(
            "EPHEMERAL_IMAGE_RETENTION_DAYS", "IMAGE_RETENTION_DAYS"
        ),
    )

    database_url: str = "postgresql+asyncpg://ephemeral:ephemeral@db:5432/ephemeral"

    github_app_id: str = ""
    github_app_client_id: str = ""
    github_app_private_key_path: str = "/app/secrets/github-app.pem"
    github_webhook_secret: str = ""
    github_api_base_url: str = "https://api.github.com"
    # Git transport base for PR fetches (tests point it at file:// repos).
    github_git_base_url: str = "https://github.com"

    @property
    def secret_configured(self) -> bool:
        """True when a real webhook secret is configured.

        A blank or whitespace-only secret means HMAC would be keyed with
        public knowledge; callers must treat this as unconfigured.
        """
        return bool(self.github_webhook_secret.strip())

    docker_host: str = "unix:///var/run/docker.sock"

    traefik_domain: str = "ephemeral.local"
    default_port: int = 3000

    # Comma-separated ``owner/repo`` allowlists (server-side policy).
    # harden_optout_repos: repos whose PRs may relax web-container
    # hardening via the `ephemeral.harden=false` label. Everyone else's
    # label is ignored and full hardening is applied.
    harden_optout_repos: str = Field(
        default="",
        validation_alias=AliasChoices(
            "EPHEMERAL_HARDEN_OPTOUT_REPOS", "HARDEN_OPTOUT_REPOS"
        ),
    )
    # compose_trusted_repos: repos whose compose files may declare
    # privileged constructs (socket mounts, host PIDs/network, root
    # binds). Everyone else's stack is filtered before `compose up`.
    compose_trusted_repos: str = Field(
        default="",
        validation_alias=AliasChoices(
            "EPHEMERAL_COMPOSE_TRUSTED_REPOS", "COMPOSE_TRUSTED_REPOS"
        ),
    )

    # --- V2 Phase B (plan §1.6, §1.8, §1.9, §1.13) ---------------------
    # Ingress mode decides preview URL scheme and Traefik router labels:
    # "local" (http, web entrypoint), "cloudflare-tunnel" (https at the
    # edge, web entrypoint behind cloudflared), "acme" (Traefik TLS on
    # websecure with the "le" certresolver).
    ingress: str = Field(
        default="local",
        validation_alias=AliasChoices("EPHEMERAL_INGRESS", "INGRESS"),
    )
    acme_email: str = ""
    # Optional Traefik basicauth users string ("user:$apr1$...") applied to
    # every preview router; empty disables preview auth.
    preview_basic_auth: str = Field(
        default="",
        validation_alias=AliasChoices(
            "EPHEMERAL_PREVIEW_BASIC_AUTH", "PREVIEW_BASIC_AUTH"
        ),
    )

    # Trust policy (§1.6).
    allowed_owners: str = Field(
        default="",
        validation_alias=AliasChoices("EPHEMERAL_ALLOWED_OWNERS", "ALLOWED_OWNERS"),
    )
    allowed_repos: str = Field(
        default="",
        validation_alias=AliasChoices("EPHEMERAL_ALLOWED_REPOS", "ALLOWED_REPOS"),
    )
    fork_prs: str = Field(
        default="label",
        validation_alias=AliasChoices("EPHEMERAL_FORK_PRS", "FORK_PRS"),
    )
    fork_label: str = Field(
        default="ephemeral:preview",
        validation_alias=AliasChoices("EPHEMERAL_FORK_LABEL", "FORK_LABEL"),
    )
    skip_drafts: bool = Field(
        default=True,
        validation_alias=AliasChoices("EPHEMERAL_SKIP_DRAFTS", "SKIP_DRAFTS"),
    )

    # Per-container preview limits, injected via the override file (§1.8).
    preview_memory: str = Field(
        default="512m",
        validation_alias=AliasChoices("EPHEMERAL_PREVIEW_MEMORY", "PREVIEW_MEMORY"),
    )
    preview_cpus: str = Field(
        default="0.5",
        validation_alias=AliasChoices("EPHEMERAL_PREVIEW_CPUS", "PREVIEW_CPUS"),
    )
    preview_pids: int = Field(
        default=256,
        validation_alias=AliasChoices("EPHEMERAL_PREVIEW_PIDS", "PREVIEW_PIDS"),
    )
    # Seconds allowed for `up --wait` + HTTP readiness probe.
    preview_ready_timeout: int = Field(
        default=180,
        validation_alias=AliasChoices(
            "EPHEMERAL_PREVIEW_READY_TIMEOUT", "PREVIEW_READY_TIMEOUT"
        ),
    )
    # Internal Traefik address the backend uses for the readiness probe.
    traefik_internal_url: str = "http://traefik:80"

    # --- v0.1 isolation (PRD W2.1, W2.3) -------------------------------
    # Traefik container the backend connects to each preview's own edge
    # network (``<project>_default``) after ``up`` and disconnects before
    # any ``compose down``. Previews never join the shared proxy network.
    traefik_container: str = Field(
        default="traefik",
        validation_alias=AliasChoices(
            "EPHEMERAL_TRAEFIK_CONTAINER", "TRAEFIK_CONTAINER"
        ),
    )
    # Egress guard (host firewall for preview networks). "Active" means
    # this container exists, is running and its healthcheck is healthy.
    guard_container: str = Field(
        default="ephemeral-egress-guard",
        validation_alias=AliasChoices(
            "EPHEMERAL_GUARD_CONTAINER", "GUARD_CONTAINER"
        ),
    )
    # With a non-local ingress, previews are not built while the guard is
    # inactive unless this is true (then a warning is logged per build).
    allow_unguarded: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "EPHEMERAL_ALLOW_UNGUARDED", "ALLOW_UNGUARDED"
        ),
    )

    # --- v0.1 build isolation (security review C1, H1-H3, L3) ---------
    # "isolated": every build runs in a per-repo docker-container buildx
    # builder on the guarded ``ephemeral-build`` bridge (ephbuild0), so
    # build-time fetches pass the egress guard and caches are per repo.
    # "daemon": the daemon's embedded BuildKit (build-time fetches are
    # NOT guarded). Unknown values mean "isolated".
    builder: str = Field(
        default="isolated",
        validation_alias=AliasChoices("EPHEMERAL_BUILDER", "BUILDER"),
    )
    buildkit_image: str = Field(
        default="moby/buildkit:buildx-stable-1@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c",
        validation_alias=AliasChoices("EPHEMERAL_BUILDKIT_IMAGE", "BUILDKIT_IMAGE"),
    )
    # Resource caps for each isolated builder container ("" = no cap).
    builder_memory: str = Field(
        default="2g",
        validation_alias=AliasChoices("EPHEMERAL_BUILDER_MEMORY", "BUILDER_MEMORY"),
    )
    builder_cpus: str = Field(
        default="2",
        validation_alias=AliasChoices("EPHEMERAL_BUILDER_CPUS", "BUILDER_CPUS"),
    )
    # Most services one preview project may define.
    max_services: int = Field(
        default=20,
        validation_alias=AliasChoices("EPHEMERAL_MAX_SERVICES", "MAX_SERVICES"),
    )
    # The backend image repository (same variable docker-compose.yml uses):
    # previews may never reference or overwrite it.
    backend_image: str = Field(
        default="ghcr.io/jkerketta/ephemeral-backend",
        validation_alias=AliasChoices("EPHEMERAL_IMAGE"),
    )

    @property
    def builder_mode(self) -> str:
        """``isolated`` or ``daemon``; anything else fails closed."""
        mode = (self.builder or "").strip().lower()
        return "daemon" if mode == "daemon" else "isolated"

    # --- V2 Phase C (plan C1-C4) -------------------------------------
    # Durable job worker: concurrent builds across distinct PRs (one job
    # per PR at a time), poll interval, retry budget before "dead".
    max_concurrent_builds: int = Field(
        default=2,
        validation_alias=AliasChoices(
            "EPHEMERAL_MAX_CONCURRENT_BUILDS", "MAX_CONCURRENT_BUILDS"
        ),
    )
    worker_poll_interval: float = Field(
        default=1.0,
        validation_alias=AliasChoices(
            "EPHEMERAL_WORKER_POLL_INTERVAL", "WORKER_POLL_INTERVAL"
        ),
    )
    job_max_attempts: int = Field(
        default=3,
        validation_alias=AliasChoices("EPHEMERAL_JOB_MAX_ATTEMPTS", "JOB_MAX_ATTEMPTS"),
    )
    # Caps, TTL and disk guard (C3).
    max_previews: int = Field(
        default=10,
        validation_alias=AliasChoices("EPHEMERAL_MAX_PREVIEWS", "MAX_PREVIEWS"),
    )
    preview_ttl_hours: int = Field(
        default=168,
        validation_alias=AliasChoices(
            "EPHEMERAL_PREVIEW_TTL_HOURS", "PREVIEW_TTL_HOURS"
        ),
    )
    min_free_gb: float = Field(
        default=10.0,
        validation_alias=AliasChoices("EPHEMERAL_MIN_FREE_GB", "MIN_FREE_GB"),
    )
    # Path whose filesystem is checked by the disk guard (the daemon's
    # data root is not visible from the backend container; operators can
    # mount it and point this at the mount).
    disk_guard_path: str = Field(
        default="/",
        validation_alias=AliasChoices("EPHEMERAL_DISK_GUARD_PATH", "DISK_GUARD_PATH"),
    )
    build_cache_keep_gb: float = Field(
        default=10.0,
        validation_alias=AliasChoices(
            "EPHEMERAL_BUILD_CACHE_KEEP_GB", "BUILD_CACHE_KEEP_GB"
        ),
    )
    # Reconciler loop period (C2); 0 disables the periodic loop (startup
    # pass still runs).
    reconcile_interval: float = Field(
        default=300.0,
        validation_alias=AliasChoices(
            "EPHEMERAL_RECONCILE_INTERVAL", "RECONCILE_INTERVAL"
        ),
    )
    # Background loops (worker + reconciler) can be disabled for tests
    # and one-off admin commands.
    run_background_loops: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "EPHEMERAL_RUN_BACKGROUND_LOOPS", "RUN_BACKGROUND_LOOPS"
        ),
    )

    @property
    def preview_domain(self) -> str:
        """Base domain for preview hostnames (alias of TRAEFIK_DOMAIN)."""
        return self.traefik_domain

    @property
    def allowed_owners_set(self) -> frozenset[str]:
        return parse_repo_list(self.allowed_owners)

    @property
    def allowed_repos_set(self) -> frozenset[str]:
        return parse_repo_list(self.allowed_repos)

    @property
    def harden_optout_repos_set(self) -> frozenset[str]:
        return parse_repo_list(self.harden_optout_repos)

    @property
    def compose_trusted_repos_set(self) -> frozenset[str]:
        return parse_repo_list(self.compose_trusted_repos)


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()

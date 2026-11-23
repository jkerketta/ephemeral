"""Application configuration using Pydantic Settings."""

from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    )

    app_version: str = "1.0.0"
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

"""Application configuration using Pydantic Settings."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    app_version: str = "1.0.0"
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    # Debug mode gates developer conveniences (SQL echo, API docs) that
    # must stay off in production.
    debug: bool = False

    database_url: str = "postgresql+asyncpg://ephemeral:ephemeral@db:5432/ephemeral"

    github_app_id: str = ""
    github_app_client_id: str = ""
    github_app_private_key_path: str = "/app/secrets/github-app.pem"
    github_webhook_secret: str = ""
    github_api_base_url: str = "https://api.github.com"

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


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()

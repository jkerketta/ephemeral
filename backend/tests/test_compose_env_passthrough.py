"""Repo contracts for docker-compose.yml: settings reach the backend, and
infrastructure images are pinned by digest (C1).

The backend service has no ``env_file`` (``.env`` also carries compose-only
secrets such as CLOUDFLARE_TUNNEL_TOKEN), so every ``Settings`` field needs
an explicit ``${VAR:-default}`` pass-through whose default equals
``app/config.py``; otherwise setting it in ``.env`` silently does nothing.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from pydantic import TypeAdapter

from app.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]

# Settings fields deliberately not passed through as ${VAR:-default}.
EXCLUDED = {
    # The image's CMD starts uvicorn on 0.0.0.0:8000 regardless.
    "app_host": "ignored by the image CMD",
    "app_port": "ignored by the image CMD",
    # Composed from POSTGRES_PASSWORD; must point at the bundled db.
    "database_url": "composed",
    # Fixed container path; the host path is the volume source.
    "github_app_private_key_path": "fixed container path",
}

# Not Settings fields but read by the backend: must be passed.
EXTRA_PASSTHROUGH: dict[str, str | None] = {
    "EPHEMERAL_METRICS": "1",  # routers/metrics.py reads os.environ
}

# Settings added by the isolated-builder work: pinned by name so a rename
# on either side fails here rather than silently going dead.
REQUIRED_NAMES = {
    "EPHEMERAL_BUILDER",
    "EPHEMERAL_MAX_SERVICES",
    "EPHEMERAL_IMAGE",
    "EPHEMERAL_BUILDKIT_IMAGE",
    "EPHEMERAL_BUILDER_MEMORY",
    "EPHEMERAL_BUILDER_CPUS",
}

_REF = re.compile(r"^\$\{(?P<name>[A-Z0-9_]+):-(?P<default>.*)\}$")


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())


@pytest.fixture(scope="module")
def backend_env(compose: dict) -> dict[str, str | None]:
    env: dict[str, str | None] = {}
    for entry in compose["services"]["ephemeral"]["environment"]:
        key, sep, value = str(entry).partition("=")
        env[key] = value if sep else None
    return env


def _primary(name: str) -> str:
    field = Settings.model_fields[name]
    choices = getattr(field.validation_alias, "choices", None)
    if choices:
        return str(choices[0])
    if isinstance(field.validation_alias, str):
        return field.validation_alias
    return name.upper()


def test_backend_has_no_env_file(compose: dict) -> None:
    assert "env_file" not in compose["services"]["ephemeral"]


def test_exclusions_are_real_fields() -> None:
    assert set(EXCLUDED) <= set(Settings.model_fields)


@pytest.mark.parametrize(
    "field", sorted(set(Settings.model_fields) - set(EXCLUDED))
)
def test_every_setting_is_passed_through_with_its_default(
    backend_env: dict[str, str | None], field: str
) -> None:
    var = _primary(field)
    assert var in backend_env, (
        f"{var} (Settings.{field}) is not in the backend's environment in "
        "docker-compose.yml, so setting it in .env does nothing"
    )
    value = backend_env[var]
    if value is None:  # value-less pass-through: config default applies
        return
    match = _REF.match(value)
    assert match and match["name"] == var, f"{var}={value} is not ${{{var}:-...}}"
    info = Settings.model_fields[field]
    parsed = TypeAdapter(info.annotation).validate_python(match["default"])
    assert parsed == info.default, (
        f"{var}: compose default {match['default']!r} != config.py {info.default!r}"
    )


def test_composed_values_are_present(backend_env: dict[str, str | None]) -> None:
    assert "${POSTGRES_PASSWORD" in (backend_env["DATABASE_URL"] or "")
    assert backend_env["GITHUB_APP_PRIVATE_KEY_PATH"] == "/app/secrets/github-app.pem"


@pytest.mark.parametrize(("var", "default"), sorted(EXTRA_PASSTHROUGH.items()))
def test_extra_backend_variables_are_passed(
    backend_env: dict[str, str | None], var: str, default: str | None
) -> None:
    assert var in backend_env
    if default is None:
        assert backend_env[var] is None
    else:
        assert backend_env[var] == f"${{{var}:-{default}}}"


def test_builder_settings_are_passed_through(
    backend_env: dict[str, str | None],
) -> None:
    missing = sorted(REQUIRED_NAMES - set(backend_env))
    assert not missing, missing


def test_compose_only_secrets_stay_out_of_the_backend(
    backend_env: dict[str, str | None],
) -> None:
    assert "CLOUDFLARE_TUNNEL_TOKEN" not in backend_env
    assert "TUNNEL_TOKEN" not in backend_env


# --- C1: infrastructure images are digest-pinned ----------------------------

BACKEND_IMAGE = (
    "${EPHEMERAL_IMAGE:-ghcr.io/jkerketta/ephemeral-backend}:${EPHEMERAL_VERSION:-0.1.0}"
)
_PINNED = re.compile(r"^[a-z0-9./-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")


def test_every_infrastructure_image_is_digest_pinned(compose: dict) -> None:
    images = {
        name: svc.get("image") for name, svc in compose["services"].items()
    }
    assert {"traefik", "db", "cloudflared"} <= set(images)
    for name, image in images.items():
        if image == BACKEND_IMAGE:
            continue  # our own release image (pulled by `ephemeral start`)
        assert image and _PINNED.match(image), (
            f"service {name}: image {image!r} must be <repo>:<tag>@sha256:<digest>"
        )


def test_only_backend_and_guard_use_the_release_image(compose: dict) -> None:
    users = sorted(
        name
        for name, svc in compose["services"].items()
        if svc.get("image") == BACKEND_IMAGE
    )
    assert users == ["egress-guard", "ephemeral"]


def test_traefik_platform_pin_is_kept(compose: dict) -> None:
    traefik = compose["services"]["traefik"]
    assert traefik["image"].startswith("traefik:")
    assert _PINNED.fullmatch(traefik["image"])
    assert traefik["platform"] == "${TRAEFIK_PLATFORM:-linux/amd64}"


def test_config_docs_treat_value_less_entries_as_dotenv(tmp_path: Path) -> None:
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "gen_config_docs_passthrough", REPO_ROOT / "scripts" / "gen-config-docs.py"
    )
    assert spec is not None and spec.loader is not None
    gen = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gen
    spec.loader.exec_module(gen)
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text(
        "services:\n  ephemeral:\n    environment:\n      - FOO\n      - BAR=fixed\n"
    )
    env = gen.compose_backend_env(compose_file)
    assert env == {"FOO": "${FOO}", "BAR": "fixed"}
    assert gen.source_of(["FOO"], env) == "`.env`"
    assert gen.source_of(["BAR"], env) == "fixed by compose"

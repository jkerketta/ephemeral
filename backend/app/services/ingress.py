"""Ingress contract: preview URL scheme and Traefik router labels.

The pipeline never hardcodes ``http(s)://`` or entrypoints: it asks this
module. Modes (``EPHEMERAL_INGRESS``, plan §1.9):

- ``local``: plain http on the ``web`` entrypoint (dev / LAN).
- ``cloudflare-tunnel``: cloudflared terminates TLS at the edge and
  forwards to Traefik's ``web`` entrypoint, so URLs are https while the
  router stays on ``web``.
- ``acme``: Traefik terminates TLS on ``websecure`` with the ``le``
  certificate resolver.
"""

from __future__ import annotations

from app.config import Settings, get_settings

INGRESS_MODES = ("local", "cloudflare-tunnel", "acme")
CERT_RESOLVER = "le"
PREVIEW_AUTH_MIDDLEWARE = "ephemeral-preview-auth"


def ingress_mode(settings: Settings | None = None) -> str:
    """Return the configured ingress mode, failing closed on typos."""
    settings = settings or get_settings()
    mode = (settings.ingress or "local").strip().lower()
    if mode not in INGRESS_MODES:
        raise ValueError(
            f"EPHEMERAL_INGRESS={settings.ingress!r} is not one of {INGRESS_MODES}"
        )
    return mode


def url_scheme(settings: Settings | None = None) -> str:
    """``http`` for local ingress, ``https`` otherwise."""
    return "http" if ingress_mode(settings) == "local" else "https"


def preview_url(hostname: str, settings: Settings | None = None) -> str:
    """Public URL for a preview hostname."""
    return f"{url_scheme(settings)}://{hostname}"


def router_labels(
    router: str,
    hostname: str,
    port: int,
    settings: Settings | None = None,
    *,
    network: str,
) -> dict[str, str]:
    """Traefik labels routing ``hostname`` to ``port`` under ``router``.

    ``network`` is the preview's own edge network (``<project>_default``,
    W2.1): Traefik reaches the container there, never via the shared
    proxy network.
    """
    settings = settings or get_settings()
    mode = ingress_mode(settings)
    prefix = f"traefik.http.routers.{router}"
    labels = {
        "traefik.enable": "true",
        "traefik.docker.network": network,
        f"{prefix}.rule": f"Host(`{hostname}`)",
        f"{prefix}.entrypoints": "websecure" if mode == "acme" else "web",
        f"traefik.http.services.{router}.loadbalancer.server.port": str(port),
    }
    if mode == "acme":
        labels[f"{prefix}.tls"] = "true"
        labels[f"{prefix}.tls.certresolver"] = CERT_RESOLVER
    if settings.preview_basic_auth.strip():
        mw = PREVIEW_AUTH_MIDDLEWARE
        # Compose labels: "$" must be doubled to survive interpolation.
        users = settings.preview_basic_auth.strip().replace("$", "$$")
        labels[f"traefik.http.middlewares.{mw}.basicauth.users"] = users
        labels[f"{prefix}.middlewares"] = mw
    return labels

"""Docker container management service.

Handles building preview images from PR branches,
starting/stopping preview containers, managing Traefik labels
for dynamic routing, and cleanup of expired environments.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

import docker
import git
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


def preview_hostname(pr_number: int, domain: str, scope: str | None = None) -> str:
    """Build the preview hostname for a PR.

    ``scope`` (a sanitized repo name) keeps hostnames unique per
    (repo, PR) — PR numbers are only unique per repository.
    """
    if scope:
        return f"pr-{pr_number}-{scope}.{domain}"
    return f"pr-{pr_number}.{domain}"


def traefik_labels(
    pr_number: int,
    domain: str,
    port: int,
    scope: str | None = None,
) -> dict[str, str]:
    """Build the per-preview Traefik label set for a preview environment.

    Router/service names and Host rules are namespaced with ``scope`` so
    concurrent previews of different repos can never collide in Traefik.
    """
    router = (
        f"preview-{scope}-{pr_number}" if scope else f"preview-{pr_number}"
    )
    return {
        "ephemeral.preview": "true",
        "ephemeral.pr": str(pr_number),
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
    """Convert container ``Mounts`` into ``containers.run`` volumes kwargs."""
    volumes: dict[str, Any] = {}
    for mount in mounts or []:
        mount_type = mount.get("Type")
        destination = mount.get("Destination")
        if mount_type == "volume":
            source = mount.get("Name")
        elif mount_type == "bind":
            source = mount.get("Source")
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


class DockerServiceError(Exception):
    """Base exception for Docker service errors."""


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
    ) -> list[str]:
        """Bring up a Compose stack. Runs in thread pool.

        Runs ``docker compose -p <project> [-f <file>] up -d --build``
        inside ``repo_path``, then returns the stack's container IDs.
        """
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
        """Tear down a Compose stack including volumes. Runs in thread pool.

        When ``compose_file`` is given it is passed explicitly via ``-f``;
        otherwise Compose falls back to the project metadata stored on the
        running containers' labels (used by teardown, which has no checkout).
        """
        down_cmd = ["docker", "compose", "-p", project]
        if compose_file is not None:
            down_cmd += ["-f", str(compose_file)]
        down_cmd += ["down", "-v"]
        try:
            subprocess.run(
                down_cmd,
                check=True,
                capture_output=True,
                timeout=COMPOSE_TIMEOUT,
            )
            logger.info("Compose project '%s' torn down with volumes", project)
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
    ) -> str:
        """Attach a Compose stack's web service to Traefik. Runs in thread pool.

        Docker labels cannot be added after container creation, so the
        web-labeled container is inspected, removed, and recreated with the
        identical config plus the per-preview Traefik label set. The
        recreated container is reconnected to every network the original
        belonged to with its original aliases (compose service DNS like
        ``db`` keeps resolving) and its Cmd/Entrypoint/volumes/WorkingDir/
        User are preserved.

        Set label ``ephemeral.harden=false`` on the web service to opt out
        of read_only/user/pids_limit/tmpfs hardening (e.g. for images that
        need a writable root filesystem).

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
                ),
            },
            "detach": True,
            "network": NETWORK_NAME,
            "environment": env,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
        }

        harden = (
            stack_labels.get(HARDEN_LABEL_KEY, "true").strip().lower() != "false"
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
        """Clone a repo branch at a commit into dest. Runs in thread pool."""
        try:
            repo = git.Repo.clone_from(
                repository,
                str(dest),
                branch=branch,
                depth=1,
            )
        except git.exc.GitCommandError as exc:
            raise DockerServiceError(
                f"Failed to clone repository: {exc}"
            ) from exc

        try:
            repo.git.checkout(commit_sha)
        except git.exc.GitCommandError as exc:
            raise DockerServiceError(
                f"Failed to checkout commit {commit_sha}: {exc}"
            ) from exc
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
        """Stop and remove a preview container. Runs in thread pool."""
        client = self._get_client()
        try:
            container = client.containers.get(container_id)
            container.stop(timeout=10)
            container.remove(force=True)
            logger.info("Stopped and removed container %s", container_id[:12])
        except NotFound:
            logger.warning("Container %s not found, already removed", container_id[:12])
        except DockerException as exc:
            raise DockerServiceError(
                f"Failed to stop container: {exc}"
            ) from exc

    async def stop_container(self, container_id: str) -> None:
        """Stop and remove a preview container."""
        await asyncio.get_running_loop().run_in_executor(
            get_docker_executor(), self._stop_container_sync, container_id
        )

    async def sweep_stale_images(self, max_age_days: int = 7) -> list[str]:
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
                created = float((image.attrs or {}).get("Created", 0))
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
            status="running",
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


def _safe_tag(value: str) -> str:
    """Sanitize a string for use as a Docker image tag."""
    return re.sub(r"[^a-zA-Z0-9._-]", "", value)[:64]

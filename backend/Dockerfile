FROM python:3.12-slim

# The backend orchestrates previews by shelling out to `git` and
# `docker` / `docker compose` / `docker buildx` against the mounted
# daemon socket. TARGETARCH is provided by BuildKit so both amd64 and
# arm64 hosts get matching binaries. Both download hosts use uname-style
# directory names (x86_64, aarch64), not Go-style TARGETARCH names
# (amd64, arm64), so map before building the URLs.
ARG TARGETARCH
ARG DOCKER_CLI_VERSION=27.5.1
ARG DOCKER_COMPOSE_VERSION=2.34.0
# BuildKit builder for `docker compose build` (RUN --mount, # syntax=...).
# Assets are Go-arch named (buildx-v<ver>.linux-<amd64|arm64>) and
# verified against the release's checksums.txt.
ARG DOCKER_BUILDX_VERSION=0.19.3
# Pinned sha256 digests for integrity verification (download.docker.com
# publishes no checksum files for the static archives, so these are
# computed and hardcoded). Tradeoff: Docker has historically re-uploaded
# archives with changed digests — a rebuild would then fail closed here
# until the ARGs are updated, which is acceptable for an image that holds
# a read-write docker.sock.
ARG DOCKER_CLI_TGZ_SHA256_X86_64=4f798b3ee1e0140eab5bf30b0edc4e84f4cdb53255a429dc3bbae9524845d640
ARG DOCKER_CLI_TGZ_SHA256_AARCH64=e6b53725a73763ab3f988c73f8772eaed429754c1a579db5ff11f21990fd1817

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates curl coreutils iptables \
    && rm -rf /var/lib/apt/lists/*
# iptables (Debian's default iptables-nft) is only used by the egress-guard
# service (guard/egress-guard.sh, host network + NET_ADMIN); the backend
# itself never touches the host firewall.

# Docker CLI (static binary) + Compose v2 plugin into a cli-plugins
# search path, so `docker compose ...` works for any user in the image.
# Both downloads are digest-verified before install: the CLI tgz against
# the pinned ARGs above (both arches must pass), compose against its
# official .sha256 release asset.
RUN ARCH_DIR=$(case "${TARGETARCH}" in \
      amd64) echo x86_64 ;; \
      arm64) echo aarch64 ;; \
      *) echo "${TARGETARCH}" ;; \
    esac) \
    && mkdir -p /usr/local/lib/docker/cli-plugins /tmp/docker-install \
    && cd /tmp/docker-install \
    && printf '%s  docker-x86_64.tgz\n%s  docker-aarch64.tgz\n' \
      "${DOCKER_CLI_TGZ_SHA256_X86_64}" "${DOCKER_CLI_TGZ_SHA256_AARCH64}" > digests.txt \
    && curl -fsSL -o docker-x86_64.tgz \
      "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz" \
    && curl -fsSL -o docker-aarch64.tgz \
      "https://download.docker.com/linux/static/stable/aarch64/docker-${DOCKER_CLI_VERSION}.tgz" \
    && sha256sum -c digests.txt \
    && tar xzf "docker-${ARCH_DIR}.tgz" --strip-components=1 \
      -C /usr/local/bin docker/docker \
    && curl -fsSL -o "docker-compose-linux-${ARCH_DIR}" \
      "https://github.com/docker/compose/releases/download/v${DOCKER_COMPOSE_VERSION}/docker-compose-linux-${ARCH_DIR}" \
    && curl -fsSL -o "docker-compose-linux-${ARCH_DIR}.sha256" \
      "https://github.com/docker/compose/releases/download/v${DOCKER_COMPOSE_VERSION}/docker-compose-linux-${ARCH_DIR}.sha256" \
    && sha256sum -c "docker-compose-linux-${ARCH_DIR}.sha256" \
    && mv "docker-compose-linux-${ARCH_DIR}" /usr/local/lib/docker/cli-plugins/docker-compose \
    && chmod +x /usr/local/lib/docker/cli-plugins/docker-compose \
    && cd / && rm -rf /tmp/docker-install \
    && git --version \
    && docker --version \
    && docker compose version

# docker-buildx CLI plugin (R15): fail closed unless exactly one
# checksums.txt line names this arch's asset and its sha256 matches.
RUN BUILDX_ARCH=$(case "${TARGETARCH}" in \
      amd64|arm64) echo "${TARGETARCH}" ;; \
      *) echo "unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac) \
    && BUILDX_ASSET="buildx-v${DOCKER_BUILDX_VERSION}.linux-${BUILDX_ARCH}" \
    && BUILDX_URL="https://github.com/docker/buildx/releases/download/v${DOCKER_BUILDX_VERSION}" \
    && mkdir -p /usr/local/lib/docker/cli-plugins /tmp/buildx-install \
    && cd /tmp/buildx-install \
    && curl -fsSL -o "${BUILDX_ASSET}" "${BUILDX_URL}/${BUILDX_ASSET}" \
    && curl -fsSL -o checksums.txt "${BUILDX_URL}/checksums.txt" \
    && grep -E "^[0-9a-f]{64} [ *]${BUILDX_ASSET}\$" checksums.txt > buildx.sha256 \
    && test "$(wc -l < buildx.sha256)" -eq 1 \
    && sha256sum -c buildx.sha256 \
    && mv "${BUILDX_ASSET}" /usr/local/lib/docker/cli-plugins/docker-buildx \
    && chmod +x /usr/local/lib/docker/cli-plugins/docker-buildx \
    && cd / && rm -rf /tmp/buildx-install \
    && docker buildx version

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Release metadata (W3.1). Declared after the pip layer so a version bump
# does not invalidate the dependency cache. The default must equal
# app.__version__ (tests/test_versioning.py); the release workflow passes
# the tag's version and revision explicitly.
ARG EPHEMERAL_VERSION=0.1.0
ARG EPHEMERAL_REVISION=unknown
LABEL org.opencontainers.image.title="ephemeral-backend" \
      org.opencontainers.image.description="Ephemeral PR preview orchestrator backend" \
      org.opencontainers.image.source="https://github.com/jkerketta/ephemeral" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${EPHEMERAL_VERSION}" \
      org.opencontainers.image.revision="${EPHEMERAL_REVISION}"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

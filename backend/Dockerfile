FROM python:3.12-slim

# The backend orchestrates previews by shelling out to `git` (GitPython
# needs the binary) and `docker` / `docker compose` against the mounted
# daemon socket. TARGETARCH is provided by BuildKit so both amd64 and
# arm64 hosts get matching binaries. Both download hosts use uname-style
# directory names (x86_64, aarch64), not Go-style TARGETARCH names
# (amd64, arm64), so map before building the URLs.
ARG TARGETARCH
ARG DOCKER_CLI_VERSION=27.5.1
ARG DOCKER_COMPOSE_VERSION=2.34.0
# Pinned sha256 digests for integrity verification (download.docker.com
# publishes no checksum files for the static archives, so these are
# computed and hardcoded). Tradeoff: Docker has historically re-uploaded
# archives with changed digests — a rebuild would then fail closed here
# until the ARGs are updated, which is acceptable for an image that holds
# a read-write docker.sock.
ARG DOCKER_CLI_TGZ_SHA256_X86_64=4f798b3ee1e0140eab5bf30b0edc4e84f4cdb53255a429dc3bbae9524845d640
ARG DOCKER_CLI_TGZ_SHA256_AARCH64=e6b53725a73763ab3f988c73f8772eaed429754c1a579db5ff11f21990fd1817

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates curl coreutils \
    && rm -rf /var/lib/apt/lists/*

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

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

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

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Docker CLI (static binary) + Compose v2 plugin into a cli-plugins
# search path, so `docker compose ...` works for any user in the image.
RUN ARCH_DIR=$(case "${TARGETARCH}" in \
      amd64) echo x86_64 ;; \
      arm64) echo aarch64 ;; \
      *) echo "${TARGETARCH}" ;; \
    esac) \
    && mkdir -p /usr/local/lib/docker/cli-plugins \
    && curl -fsSL \
      "https://download.docker.com/linux/static/stable/${ARCH_DIR}/docker-${DOCKER_CLI_VERSION}.tgz" \
      | tar xz --strip-components=1 -C /usr/local/bin docker/docker \
    && curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose \
      "https://github.com/docker/compose/releases/download/v${DOCKER_COMPOSE_VERSION}/docker-compose-linux-${ARCH_DIR}" \
    && chmod +x /usr/local/lib/docker/cli-plugins/docker-compose \
    && git --version \
    && docker --version \
    && docker compose version

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

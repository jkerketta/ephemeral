# Ephemeral

**Self-hosted PR preview orchestrator.** Every pull request gets a live, disposable environment — automatically.

Ephemeral listens for GitHub pull-request webhooks, builds the branch into a Docker image, runs it as an isolated container behind [Traefik](https://traefik.io/), and posts the preview URL back to the PR. When the PR is merged or closed, the environment is torn down automatically. Everything runs on your own hardware — no cloud vendor, no per-preview billing.

## Quick start

Install from a checkout (macOS and Linux, requires Docker):

```bash
git clone https://github.com/jkerketta/ephemeral.git && cd ephemeral && ./installer/install.sh
```

Then:

```bash
ephemeral start
```

The installer clones this repo to `~/.ephemeral`, checks Docker + Compose v2, writes your GitHub App settings to `.env` (prompts read from the terminal, secrets never echoed), and puts the `ephemeral` CLI on your `PATH`. Re-running it is safe — it updates an existing install in place.

For scripted environments use `--ci`, which configures only from environment variables (`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `GITHUB_WEBHOOK_SECRET`) and skips all prompts.

After starting the stack, expose your webhook endpoint through a tunnel so GitHub can reach it:

```bash
ngrok http 80
# or
cloudflared tunnel --url http://localhost:80
```

Point your GitHub App's webhook URL at `https://<your-tunnel-hostname>/webhook`.

Then set `EPHEMERAL_TUNNEL_HOST` to that hostname (hostname only, no backticks)
in `.env` and recreate the stack (`docker compose up -d` or `ephemeral stop
&& ephemeral start`). The backend router matches both `TRAEFIK_DOMAIN` and the
tunnel hostname, so webhook deliveries that arrive with the tunnel's `Host`
header route to the backend instead of 404ing. Leave it unset when running
without a tunnel.

## CLI

| Command | Description |
| --- | --- |
| `ephemeral start` | Start the stack (Traefik, backend, Postgres) and wait until `/health` returns 200 |
| `ephemeral stop` | Stop the stack; data volumes are preserved |
| `ephemeral status` | Container states, backend health, and active preview-environment count |
| `ephemeral logs [service]` | Follow compose logs (`traefik`, `ephemeral`, or `db`) |

## How it works

```
PR opened/synced ──▶ GitHub App webhook ──▶ Ephemeral backend
                                                │
                        builds branch image ◀───┘
                                │
                     container + Traefik route (unique URL)
                                │
                      preview link commented on PR
                                │
                  PR merged/closed ──▶ auto teardown
```

Preview containers are labeled `ephemeral.preview=true`, which is what `ephemeral status` counts.

## Repository layout

| Path | Purpose |
| --- | --- |
| `backend/` | FastAPI service: webhook handling, Docker orchestration, GitHub API client |
| `installer/` | One-line install script and the `ephemeral` CLI |
| `frontend/` | Static landing page (plain HTML/CSS/JS, no build step) |
| `traefik/` | Traefik v3 static configuration |
| `docker-compose.yml` | Ephemeral's own stack: `traefik` + `ephemeral` + `db` |
| `testapp/` | Sample Compose app (Next.js + Prisma + Postgres) used for E2E validation |
| `docs/` | Validation guides: master checklist ([`VALIDATION.md`](./docs/VALIDATION.md)) and per-phase E2E notes |

Preview hostnames include a sanitized repo scope —
`pr-{n}-{owner}{repo}.<domain>` — so PR numbers can never collide across
repositories, and compose projects are named
`ephemeral-pr-{n}-{owner}{repo}`.

### Network topology

Previews attach only to their own compose-project network plus the shared
`ephemeral-proxy` bridge that Traefik also sits on. The backend and Postgres
live on a separate `ephemeral-control` network that preview containers never
join — PR workloads cannot reach the state DB or the orchestrator.

## Development

```bash
git clone https://github.com/jkerketta/ephemeral.git
cd ephemeral
docker compose up -d          # build and run the full stack
./installer/setup-cli.sh      # put the CLI on PATH
```

Copy `.env.example` to `.env` and fill in your GitHub App values (`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `GITHUB_WEBHOOK_SECRET`) — every variable is documented inline there. Backend tests live in `backend/tests/`; run them with:

```bash
cd backend && python -m pytest --cov=app
```

## Documentation

- [`docs/VALIDATION.md`](./docs/VALIDATION.md) — master V1 acceptance checklist with exact commands and expected output
- [`docs/testing-phase4.md`](./docs/testing-phase4.md) — manual E2E walkthrough for Compose-stack apps
- [`CHANGELOG.md`](./CHANGELOG.md) — what shipped in each phase

> **Note:** This is a private project. See the repo for contribution details.

## Features

- Verified GitHub App webhook ingestion (`pull_request` opened / synchronize /
  closed)
- Per-PR Docker previews routed by Traefik (`pr-{n}-{repo}.<domain>`)
- Preview URL posted as a PR comment; commit status kept up to date
- Concurrency-safe: per-(repo, PR) asyncio locks guard the lifecycle
- Compose apps supported — mark your web service with `ephemeral.web=true`

## Compose apps supported

If your repo has a compose file (detected in precedence order `compose.yaml` >
`compose.yml` > `docker-compose.yml`), Ephemeral brings the whole stack up with
`docker compose -p ephemeral-pr-{n}-{sanitized-repo} -f <file> up -d --build`
and routes traffic to the service you mark with the `ephemeral.web=true`
label:

```yaml
services:
  web:
    build: .
    labels:
      - "ephemeral.web=true"
  db:
    image: postgres:16-alpine
```

Teardown runs `docker compose -p ephemeral-pr-{n}-{sanitized-repo} down -v`,
so volumes do not outlive the PR. A working example lives in
[`testapp/`](./testapp) (Next.js + Prisma + Postgres), also mirrored at
[`jkerketta/ephemeral-test-app`](https://github.com/jkerketta/ephemeral-test-app).
Repos without a compose file keep using the single-Dockerfile flow unchanged.

### Preview security policy

PR content runs code on your host — that is the product. The backend enforces
proportionate guardrails server-side:

- Compose files are parsed before `docker compose up`; stacks declaring
  Docker socket mounts, `privileged: true`, host/numeric PIDs,
  `network_mode: host`, or bind-mounts of `/` are rejected — unless the repo
  is on the operator's `EPHEMERAL_COMPOSE_TRUSTED_REPOS` allowlist.
- The recreated web container is always hardened with `cap_drop ALL` and
  `no-new-privileges`, plus read-only rootfs / pids cap / tmpfs unless the
  owning repo is on `EPHEMERAL_HARDEN_OPTOUT_REPOS` (the
  `ephemeral.harden=false` label alone is ignored).
- Bind mounts declared by the PR never survive the web-container recreate;
  named volumes do.
- A blank `GITHUB_WEBHOOK_SECRET` fails closed: the installer and
  `ephemeral start` refuse to proceed, `/webhook` returns 503, and every
  delivery is rejected until the secret is set (`/health` reports
  `"webhook": "unconfigured"`).

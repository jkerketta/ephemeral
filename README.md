# Ephemeral

**Self-hosted PR preview orchestrator.** Every pull request gets a live, disposable environment — automatically.

Ephemeral listens for GitHub pull-request webhooks, builds the branch into a Docker image, runs it as an isolated container behind [Traefik](https://traefik.io/), and posts the preview URL back to the PR. When the PR is merged or closed, the environment is torn down automatically. Everything runs on your own hardware — no cloud vendor, no per-preview billing.

## Quick start

Requirements: macOS or Linux with Docker Engine and Compose v2, and a GitHub
account or org that you can create a GitHub App on.

1. **Choose how reviewers reach previews** ([`docs/INGRESS.md`](./docs/INGRESS.md)):

   | `EPHEMERAL_INGRESS` | Preview links | Use when |
   |---|---|---|
   | `cloudflare-tunnel` (recommended) | `https://pr-<n>-<repo>.<domain>` | behind NAT. You need a domain on Cloudflare and a tunnel token. |
   | `acme` | `https://pr-<n>-<repo>.<domain>` | a public host with ports 80 and 443 open (Let's Encrypt) |
   | `local` | `http://pr-<n>-<repo>.<domain>` | one machine or a LAN (e.g. `127.0.0.1.sslip.io`) |

   Also pick a **webhook host** for GitHub, e.g. `ephemeral.example.com`.
2. **Create a private GitHub App** with the permissions and events listed
   in [`docs/GITHUB-APP.md`](./docs/GITHUB-APP.md). Point its webhook at
   `https://<webhook-host>/webhook`, then download its private key.
3. **Install:**

   ```bash
   git clone https://github.com/jkerketta/ephemeral.git && cd ephemeral && ./installer/install.sh
   ```

   The installer checks Docker and Compose v2. It asks for the App ID, key
   path and webhook secret, then for the preview domain, the ingress mode
   (plus the tunnel token or ACME email) and the webhook host. It writes
   them to `.env` without echoing secrets and puts the `ephemeral` CLI on
   your `PATH`. Re-running it is safe. For scripted setups, `--ci` reads
   the same values from environment variables (`GITHUB_APP_ID`,
   `GITHUB_APP_PRIVATE_KEY_PATH`, `GITHUB_WEBHOOK_SECRET`,
   `TRAEFIK_DOMAIN`, `EPHEMERAL_INGRESS`, `CLOUDFLARE_TUNNEL_TOKEN`,
   `ACME_EMAIL`, `EPHEMERAL_TUNNEL_HOST`).
4. **Start:** run `ephemeral start`. It refuses to start while the webhook
   secret, the tunnel token or the ACME email that the chosen mode needs is
   missing. Then install the App on a repo and open a PR.

With a public ingress, protect previews with Cloudflare Access or
`EPHEMERAL_PREVIEW_BASIC_AUTH` ([`docs/INGRESS.md`](./docs/INGRESS.md#preview-access-control)).

### Trust policy

Only PRs that pass the server-side policy in `.env` are built. Everything
else is acknowledged and ignored, with a log line:

- `EPHEMERAL_ALLOWED_OWNERS` / `EPHEMERAL_ALLOWED_REPOS` limit which
  installations' repos are built. Both are empty by default, which allows
  any installation.
- Fork PRs follow `EPHEMERAL_FORK_PRS=label` by default: a fork PR builds
  only after someone with write access adds `ephemeral:preview`, and
  removing the label destroys the preview. The other values are `deny`
  and `allow`.
- Drafts are skipped (`EPHEMERAL_SKIP_DRAFTS=true`). Converting a PR to
  draft removes its preview, and marking it ready for review builds it.

Details are in [`docs/GITHUB-APP.md`](./docs/GITHUB-APP.md#trust-policy-and-fork-prs).

## CLI

| Command | Description |
| --- | --- |
| `ephemeral start [--build]` | Start the stack (Traefik, backend, Postgres, plus cloudflared in tunnel mode) and wait until `/health` returns 200. `--build` rebuilds the backend image. |
| `ephemeral stop` | Stop the stack; data volumes are preserved |
| `ephemeral status` | Container states, backend health, and active preview-environment count |
| `ephemeral logs [service]` | Follow compose logs (`traefik`, `ephemeral`, `db`, or `cloudflared`) |

The CLI also loads a `docker-compose.override.yml` next to
`docker-compose.yml` when one exists, for example for ACME DNS-01
([`docs/INGRESS.md`](./docs/INGRESS.md)).

## How it works

```
PR opened/synced ──▶ GitHub App webhook ──▶ Ephemeral backend
                                                │ trust policy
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
| `docker-compose.yml` | Ephemeral's own stack: `traefik` (static config as CLI args) + `ephemeral` + `db`, plus `cloudflared` under the `cloudflare` profile |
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

- [`docs/GITHUB-APP.md`](./docs/GITHUB-APP.md) — create and install the GitHub App, permissions, fork labels
- [`docs/INGRESS.md`](./docs/INGRESS.md) — Cloudflare Tunnel, ACME and local ingress; preview access control
- [`docs/OPERATOR-RUNBOOK.md`](./docs/OPERATOR-RUNBOOK.md) — live validation runbook
- [`docs/VALIDATION.md`](./docs/VALIDATION.md) — master V1 acceptance checklist with exact commands and expected output
- [`docs/testing-phase4.md`](./docs/testing-phase4.md) — manual E2E walkthrough for Compose-stack apps
- [`CHANGELOG.md`](./CHANGELOG.md) — what shipped in each phase

> **Note:** This is a private project. See the repo for contribution details.

## Features

- Verified GitHub App webhook ingestion (`pull_request` opened / reopened /
  synchronize / ready_for_review / converted_to_draft / labeled / unlabeled /
  closed), gated by an owner/repo/fork/draft trust policy
- Three ingress modes: Cloudflare Tunnel, Let's Encrypt (ACME) or local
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

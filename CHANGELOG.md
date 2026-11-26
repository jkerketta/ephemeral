# Changelog

All notable changes to Ephemeral are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/), and versions follow
[Semantic Versioning](https://semver.org/). While the major version is 0,
breaking changes may land in any minor release.

## [0.1.0] - Unreleased

First public release. Placeholder bullets; they are finalised at release time.

- **Isolation.** Each preview gets its own proxy network, so previews cannot
  reach each other, the backend or the database.
- **Egress guard.** Preview networks and builds are blocked from the LAN, the
  host and cloud metadata addresses; fail-closed unless explicitly overridden.
- **Fork policy.** The `ephemeral:preview` label is re-verified at build time
  against the labeler's repository permission.
- **Releases.** Tagged releases and a prebuilt backend image on GHCR; a fresh
  install no longer builds the backend locally.
- **Installer preflight.** Checks OS, architecture, Docker and Compose
  versions, disk space and ports, and prints a fix for each failure.
- **`ephemeral update`.** Moves to the latest release tag (or `--to vX.Y.Z`).
- **License.** Apache-2.0.
- **Security policy.** `SECURITY.md`, `docs/SECURITY-MODEL.md`, and a Code of
  Conduct.

## Pre-release history

The entries below predate public versioning. The private `v1.0.0` and
`v1.0.1` tags were used during internal development only and are not part of
the public version sequence; the first public tag is `v0.1.0`.

## Unreleased — Phase C: durability and operations (2026-11-24)

- **Durable job queue (R17).** Webhooks record the delivery (DB-backed
  replay protection) and enqueue `upsert`/`destroy` jobs in one transaction,
  then return 202. A worker runs up to `EPHEMERAL_MAX_CONCURRENT_BUILDS`
  jobs, never two for the same PR, coalesces superseded jobs, retries
  unexpected errors with backoff (30 s/2 min/10 min, then `dead`) and
  re-queues jobs interrupted by a restart.
- **Reconciler (C2).** At startup and every `EPHEMERAL_RECONCILE_INTERVAL`
  seconds: destroys orphaned `ephemeral.managed` containers, rebuilds
  previews whose containers vanished, fails builds stuck by a restart,
  expires previews idle longer than `EPHEMERAL_PREVIEW_TTL_HOURS` (default
  168, with a PR comment), sweeps images, prunes build cache above
  `EPHEMERAL_BUILD_CACHE_KEEP_GB` and old job/delivery rows.
- **Caps and disk guard (C3).** `EPHEMERAL_MAX_PREVIEWS` (default 10) and
  `EPHEMERAL_MIN_FREE_GB` (default 10) refuse new builds with a clear PR
  message; rebuilds of a running preview are never capped.
- **Ops (C4, O6).** Alembic migrations (`backend/migrations`, legacy installs
  are stamped automatically); `/ready` (DB + Docker + config) and
  `/metrics` (Prometheus), both served only to private/loopback clients.
- **CLI (C5).** `ephemeral init` (creates the GitHub App via the manifest
  flow and writes `.env` + key), `update`, `doctor`, `previews`, `destroy`,
  `rebuild`, `jobs`, `reconcile`, `logs --preview`; admin entry point
  `python -m app.admin` inside the backend.
- **CI (C6).** `.github/workflows/ci.yml`: tests (95 % gate), lint, image
  build and an end-to-end job (`scripts/e2e-local.sh`, see `docs/E2E.md`)
  with a mock GitHub API, a local git daemon and a tiny fixture app.

## Unreleased — Phase B: real end-to-end previews (2026-11-23)

- **Private repos and forks (R2, R3, R4).** The PR head is fetched from the
  base repo as `refs/pull/N/head` with an installation token passed only via
  `GIT_CONFIG_*` env (never argv/`.git/config`, scrubbed from errors); the
  fetched SHA must equal the event SHA, otherwise the job is skipped as
  superseded.
- **One compose pipeline (S2, S5, R9, R11, R12, R15).** Dockerfile-only repos
  get a synthesized compose file. Policy runs twice: raw-YAML denylist, then
  an allowlist on `docker compose config --format json` (also rejects
  PR-set `traefik.*`/`com.docker.compose.*` labels). A generated override
  file injects ownership labels, routing, hardening, `deploy.resources`
  limits (`EPHEMERAL_PREVIEW_MEMORY/CPUS/PIDS`), `ports: !reset []` and
  restart policy; `attach_traefik` recreate and the docker-py build/run path
  are gone. `build` → `up --wait` → HTTP readiness probe through Traefik;
  pushes rebuild in place and a failed build keeps the last good preview.
  Compose interpolation ignores the checkout's `.env` (empty `--env-file`).
  Backend image ships a digest-verified buildx plugin.
- **PR feedback (R10).** One sticky comment edited in place (building →
  ready/failed with reason + sanitized log tail → removed), commit status
  `ephemeral/preview`, and GitHub Deployments (`preview/pr-N`).
- **Trust policy (S6).** `EPHEMERAL_ALLOWED_OWNERS/REPOS`, fork policy
  (`EPHEMERAL_FORK_PRS=deny|label|allow`, default `label`: a maintainer adds
  `ephemeral:preview`), draft skipping; `synchronize` no longer tears down
  first.
- **Ingress (R1, S7, O4).** `EPHEMERAL_INGRESS=local|cloudflare-tunnel|acme`:
  Traefik static config moved to compose `command:` args (`traefik.yml`
  removed) with `websecure :443` + Let's Encrypt resolver, a `cloudflared`
  profile, optional preview basic auth (`EPHEMERAL_PREVIEW_BASIC_AUTH`,
  single-quote it in `.env`), and a startup warning when previews are public
  without auth. Installer and CLI configure/validate ingress;
  `ephemeral start --build`.
- **Docs (O2).** `docs/GITHUB-APP.md` (required permissions incl.
  Deployments + Commit statuses write) and `docs/INGRESS.md`.

## Unreleased — Phase A hotfixes (2026-11-23)

Finding IDs refer to `docs/history/STATUS-2026-11-23.md`.

- **Secrets no longer leak into PR stacks (S1, critical).** Every compose and
  git subprocess runs with a minimal explicit env (PATH, isolated HOME,
  DOCKER_HOST, BuildKit flags); `${GITHUB_WEBHOOK_SECRET}` in a PR compose no
  longer interpolates the backend's secret. Only the user's docker CLI plugin
  dir is linked into the isolated HOME. Git now runs via `subprocess`
  (GitPython always copied `os.environ`).
- **Compose privilege filter closes known bypasses (S2, S3).** Rejects
  `include`, cross-file `extends`, `$` interpolation in security-relevant
  keys, all bind mounts (relative ones resolve on the host), file-backed
  `secrets`/`configs`, `env_file`/build context/dockerfile outside the
  checkout (symlink-aware), dangerous `build` options, `ports`, host
  `ipc`/`uts`/`userns`/`cgroup`, unconfined `security_opt`, `sysctls`,
  `volumes_from`, `runtime`, `gpus`, external/explicitly-named networks and
  volumes, and `network_mode` other than `none`/`service:<same file>`.
- **Collision-free naming (S4, R13).** Scope is `slug(owner)-slug(repo)-hash6`
  (lowercase, ≤ 48 chars, DNS labels ≤ 63); containers/projects/hostnames
  change for new previews, teardown also cleans legacy names. Labels gain
  `ephemeral.managed` and `ephemeral.repo`.
- **No orphans on GitHub errors (R5, R14, R16).** Rows are persisted as
  `building` and committed before any GitHub call; notifications are
  best-effort; failures persist `failed`; teardown falls back to label-based
  cleanup; unique `(repository, pr_number)` index with idempotent dedupe
  guard; fixed the `teardown_preview` NameError.
- **Missed events (R8).** `reopened` builds a preview; `installation.deleted`
  / `.suspend` and `installation_repositories.removed` tear previews down.
- Compose teardown is `down -v --rmi local --remove-orphans` (R6).

- Control network now has an explicit `name: ephemeral-control` and is
  `internal: true`, so the backend's preview-strip matches the real network
  (S3, S8). Postgres password is configurable via `POSTGRES_PASSWORD`
  (default unchanged); the installer generates one for fresh `.env` files.
- App logging is now configured (`LOG_LEVEL`, optional `LOG_FORMAT=json`), so
  INFO logs are visible (R7).
- Image sweep no longer crashes on ISO-8601 `Created`; retention is
  `EPHEMERAL_IMAGE_RETENTION_DAYS` (default 3); teardown removes the
  `ephemeral-preview:` image and refuses non-preview containers (R6).
- Dropped the dead `8080:8080` Traefik publish; `TRAEFIK_PLATFORM` override;
  smoke check gains `host-disk-free` and tolerates an unexposed Traefik API (O1).

## Unreleased — Live-validation fixes (2026-09-16)

Findings from the adversarial review of the first live-host validation run
(recorded in `docs/history/VALIDATION.md`).

### Tunnel router merged and documented (HIGH-1)
- The dual-hostname backend router — the fix that made the live E2E pass —
  existed only as uncommitted drift at the deployment site. `docker-compose.yml`
  now matches `Host(TRAEFIK_DOMAIN) || Host(EPHEMERAL_TUNNEL_HOST)`, so webhook
  deliveries that arrive with the tunnel's hostname route to the backend on
  every clean deploy. `EPHEMERAL_TUNNEL_HOST` is documented in
  `.env.example`, the README tunnel section, and runbook Step 0.5 (hostname
  only, no backticks — a backtick breaks the Traefik rule and silently drops
  the router).

### Compose privilege filter extended (HIGH-2)
- The filter only rejected socket mounts, host-root binds, privileged mode,
  host/numeric PIDs, and host networking — all in a way that left
  privileged-equivalent constructs open in non-web sidecar services (which are
  never hardened on recreate). `compose_privilege_violations` now rejects, for
  any service of untrusted repos: any `devices` entry, any `cap_add` (deny-all,
  documented), `cgroup: host`, `userns_mode: host`, and bind mounts of any
  absolute host path. Seven regression tests mirror the reviewer's live probes.

### Backend image download integrity (MED-1)
- The Docker CLI tgz and compose binary were downloaded with no integrity
  check into an image holding a read-write docker.sock. The Dockerfile now
  pins sha256 digests for the CLI tgz (both arches — download.docker.com
  publishes no checksum files) and verifies compose against its official
  `.sha256` release asset, failing closed if upstream re-uploads archives
  with changed digests.

### Docs match the live record (MED-2)
- `docs/history/VALIDATION.md` records the 2026-09-16 live-host run: compose-flow E2E
  pass (open→build→route→comment→rebuild→teardown) and the four fixed live
  bugs. `CHANGELOG.md` gains entries for the validation-fix commits; the
  Phase-3 line about PR comments now reflects the shipped duplication
  behavior.

## Unreleased — Security hardening

Final security round implementing the recorded maintainer decisions from the
adversarial security review and retro-audit of v1.0.0.

### Fail-closed webhook secret (CRITICAL-1)
- A blank (or whitespace-only) `GITHUB_WEBHOOK_SECRET` previously keyed
  HMAC with the empty string — public knowledge — so anyone who could
  reach `/webhook` could forge signed webhooks and trigger builds of
  attacker-chosen repos. Now:
  - `validate_webhook_signature` rejects every delivery while no secret
    is configured, before any comparison.
  - The installer refuses to complete and `ephemeral start` refuses to
    start while the secret is blank, naming the exact `.env` fix.
  - Startup logs CRITICAL without crash-looping; `/webhook` returns 503
    until configured; `/health` stays green and reports
    `"webhook": "unconfigured"` so the gap is observable.

### Completed socket-mounted topology + network redesign (retro CRITICAL, HIGH-1)
- The documented compose deployment previously could not orchestrate
  previews at all: the backend image lacked `git`, the Docker CLI, and
  the Compose v2 plugin, and no daemon socket was mounted. The image now
  installs all three (arch-aware static CLI + compose plugin) and the
  stack mounts `/var/run/docker.sock` read-write.
- The shared preview network now has an explicit literal name,
  `ephemeral-proxy`, referenced identically by `NETWORK_NAME`,
  `docker-compose.yml`, and Traefik's `providers.docker.network`.
  Previously Compose created a per-project prefixed network Traefik had
  no interface on, so preview URLs were unroutable by default.
- Backend and Postgres moved to a separate `ephemeral-control` network.
  Previews attach only to their compose-project network(s) plus
  `ephemeral-proxy`; even a PR compose that joins its web service to the
  control net is stripped on recreate. PR workloads can no longer reach
  the state DB or orchestrator.

### Server-side harden policy (CRITICAL-2)
- `ephemeral.harden=false` was settable by any PR author in their own
  compose labels, shedding read_only/pids_limit/tmpfs from their web
  container. It is now honored only for repos on the operator's
  `EPHEMERAL_HARDEN_OPTOUT_REPOS` allowlist; for everyone else the label
  is ignored and full hardening applies. `cap_drop ALL` +
  `no-new-privileges` always survive.
- Compose files are parsed before bring-up; stacks whose services
  declare Docker socket mounts, `privileged: true`, host or numeric PIDs,
  `network_mode: host`, or bind-mounts of `/` are rejected with a clear
  error. Escape hatch: `EPHEMERAL_COMPOSE_TRUSTED_REPOS` (fail-closed
  for unknown repos).
- Bind mounts declared by the PR never survive the web-container
  recreate regardless of allowlist; named volumes do.

### Host-prep follow-ups (PR #11 review)
- `smoke-check.sh`: EXIT/INT/TERM trap removes seeded fake previews
  (interrupted runs used to leak them); leftover scan now covers
  containers named `ephemeral-pr-*` and no longer masks fake-container
  leaks.
- Operator runbook: corrected expected smoke-check output (seven checks),
  added the missing Step 1.4 (Traefik API gap), stated the Compose ≥
  v2.21 floor, marked the socket/CLI gap fixed with an upgrade path.
- Pre-publication checklist: vendored audit-findings status replaces the
  dead out-of-repo report link.

## 1.0.0 — 2026-08-23

First complete release: every pull request on an installed repository gets a
live, disposable preview environment, automatically.

### Phase 6 — Documentation and release polish
- README verified line-by-line against actual CLI and backend behavior;
  repository layout now covers `testapp/` and `docs/`.
- `docs/history/VALIDATION.md`: master acceptance checklist for V1 covering both
  preview flows end-to-end (webhook → build → route → comment → rebuild →
  teardown), with exact commands, expected output, recorded local results,
  and a live-host operator checklist.
- `.env.example`: every variable documented inline; optional `DEFAULT_PORT`
  documented; private-key path clarified as host path mounted into the
  container.
- Root compose file now forwards GitHub App settings from `.env` into the
  backend container and mounts the configured private key read-only, so the
  documented install flow works as described.
- `APP_VERSION` bumped to `1.0.0`; full test suite green at 90% coverage.

### Phase 5 — Installer and CLI (merged 2026-08-23)
- One-line installer (`installer/install.sh`): Docker/Compose v2 checks,
  repo bootstrap into `~/.ephemeral`, guided GitHub App configuration with
  secrets never echoed, idempotent re-runs, non-interactive `--ci` mode.
- `ephemeral` CLI (`start` / `stop` / `status` / `logs`): stack lifecycle,
  health wait via Traefik with Host header, preview-environment count by the
  `ephemeral.preview=true` label.
- Self-contained static landing page (`frontend/`) with offline copy button.

### Phase 4 — Compose stack previews (merged 2026-08-23)
- Repos with a compose file (`compose.yaml` > `compose.yml` >
  `docker-compose.yml`) are brought up as full stacks via
  `docker compose -p ephemeral-pr-{n}-{repo} up -d --build`.
- The service labeled `ephemeral.web=true` is recreated with per-PR Traefik
  labels while keeping its compose networks (service DNS intact),
  command, entrypoint, volumes, and user; hardening can be relaxed per
  service with `ephemeral.harden=false`.
- Teardown runs `docker compose down -v`, so stack volumes never outlive
  the PR.
- Sample app `testapp/` (Next.js + Prisma + Postgres), mirrored at
  [`jkerketta/ephemeral-test-app`](https://github.com/jkerketta/ephemeral-test-app).

### Phase 3 — Preview lifecycle hardening (merged 2026-08-23)
- Per-(repository, PR) asyncio locks make concurrent webhook deliveries safe.
- Rebuild-on-push: `synchronize` tears down then recreates the environment;
  a preview comment is posted on each synchronize.
- Commit statuses kept current across create/rebuild/teardown.
- Startup migration guard adds the `stack` column idempotently to existing
  databases.
- DB state tracking for preview environments (create/update/delete).

### Phase 2 — GitHub integration (merged 2026-08-19)
- HMAC-SHA256 webhook signature verification (`X-Hub-Signature-256`).
- GitHub App authentication: installation JWTs and cached installation
  tokens scoped per repository.
- Preview URL posted as a PR comment; commit status set on the head commit.

### Phase 1 — Core infrastructure (merged 2026-08-18)
- FastAPI backend with `/webhook` ingestion and `/health`.
- Per-PR image builds from cloned branches (`ephemeral-preview:<sha>`).
- Hardened preview containers behind Traefik v3 dynamic routing:
  read-only root filesystem, dropped capabilities, no-new-privileges,
  pids limit, tmpfs scratch space.
- PostgreSQL state store with SQLAlchemy async models.

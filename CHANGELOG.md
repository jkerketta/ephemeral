# Changelog

All notable changes to Ephemeral are documented here. Versions follow the
`APP_VERSION` reported by `GET /health`.

## 1.0.0 — 2026-08-23

First complete release: every pull request on an installed repository gets a
live, disposable preview environment, automatically.

### Phase 6 — Documentation and release polish
- README verified line-by-line against actual CLI and backend behavior;
  repository layout now covers `testapp/` and `docs/`.
- `docs/VALIDATION.md`: master acceptance checklist for V1 covering both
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
  PR comment is updated in place instead of duplicated.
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

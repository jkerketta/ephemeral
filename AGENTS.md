# Project agent memory

This file is the project's committed home for project-intrinsic agent knowledge: build, test, release, architecture, and sharp-edge notes that should travel with the code.

- Add durable project-specific notes here as they are discovered through real work.

## Build & test

- Tests: `cd backend && ../.venv-task/bin/python -m pytest --cov=app --cov-report=term-missing -q` (coverage gate: ≥95% total; currently 95%). The repo ships no lint/typecheck config.
- The checked-in `.venv` is incomplete (no `bin/`); create `.venv-task` via `python3 -m venv .venv-task && .venv-task/bin/pip install -r backend/requirements.txt`.
- Compose changes are validated with `docker compose config -q` from the repo root; shell changes with `bash -n` + `shellcheck`.
- Shell scripts (install.sh, smoke-check.sh) have no automated tests — verify with stub binaries on PATH plus a functional run before relying on them.

## Sharp edges

- `conftest.py` autouse fixture provides a session-scoped real RSA PEM and resets `app.readiness`; tests that hit `/webhook` depend on it. `readiness.reset_validation()` must be called after mutating GitHub env vars.
- Module-level singletons carry cross-test state: `webhook._background_tasks`, `webhook._seen_deliveries` (replay cache), and the docker `ThreadPoolExecutor` (lifespan shutdown swaps in a fresh pool). Clean them in fixtures or later tests fail with closed-loop/shutdown-pool errors.
- Webhook contract: PR events return **202 + background task** (tracked set, drained on lifespan shutdown); installation/unknown events stay synchronous 200.
- Security posture (captain decisions implemented 2026-08-23, filter extended 2026-09-16 per adversarial review): blank webhook secret fails closed end-to-end (`Settings.secret_configured`, readiness gate, installer/CLI refusal); network names are contractual — `NETWORK_NAME="ephemeral-proxy"` must match the explicit `name:` in docker-compose.yml and Traefik's provider filter, `ephemeral-control` (explicit `name:` equal to `CONTROL_NETWORK_NAME`, `internal: true`) is backend+DB only and previews are stripped from it in `attach_traefik`; harden opt-out (`ephemeral.harden=false`) and compose privilege bypass are gated on server allowlists (`EPHEMERAL_HARDEN_OPTOUT_REPOS`, `EPHEMERAL_COMPOSE_TRUSTED_REPOS`) and fail closed for unknown repos; the compose privilege filter matches its deny patterns on `posixpath.normpath`-canonicalized mount paths only (raw entry stays in error messages; a normalized source starting with `/..` counts as a root bind) and denies, in ANY service of untrusted repos: socket mounts, privileged, non-private pid, host networking, any `devices`, any `cap_add` (deny-all), `cgroup: host`, `userns_mode: host`, and any absolute host-path bind. `EPHEMERAL_TUNNEL_HOST` is interpolated into the backend router rule — a value containing a backtick breaks the rule and silently drops the router. Logging is configured in `app.main` (`LOG_LEVEL`); teardown refuses containers without `ephemeral.preview=true`. Repo-contract tests live in test_network_topology.py / test_backend_image.py; filter probes in test_compose_support.py.

## Current roadmap

- Gap assessment: `docs/STATUS-2026-11-23.md`; plan/spec: `docs/superpowers/plans/2026-11-23-v2-production-readiness.md` (finding IDs S*/R*/O* are cross-referenced in commits/tests).
- Until task A2 lands, the real control network is `ephemeral_ephemeral-control` (compose prefix), not the `CONTROL_NETWORK_NAME` literal.
- Live e2e without real GitHub: isolated compose project + mock GitHub API via `GITHUB_API_BASE_URL` (plan §3.3); run it beside an existing stack only with distinct container names, Traefik port, and router names (fixed `container_name`s and the `ephemeral` router name otherwise collide).

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.

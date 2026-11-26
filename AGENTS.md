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
- Module-level singletons carry cross-test state: the worker globals in `services/worker.py` (`_supervisor`, `_inflight`; tests call `worker.stop()` themselves) and the docker `ThreadPoolExecutor` (lifespan shutdown swaps in a fresh pool). Clean them in fixtures or later tests fail with closed-loop/shutdown-pool errors. The installed pytest-asyncio cannot run async fixtures — keep fixtures sync.
- Webhook contract: the webhook never builds. It records the delivery (`deliveries` table = durable replay protection, 409 on duplicates) and enqueues `upsert`/`destroy` jobs (`services/jobs.enqueue`) in one transaction, then answers: PR events **202**, installation/unknown events 200. `services/worker.py` is the only consumer (per-PR serialized, retries 30s/120s/600s then `dead`). Any test that POSTs past signature checks needs the `queue_db` fixture from `tests/queue_helpers.py`.
- Security posture (captain decisions implemented 2026-08-23, filter extended 2026-09-16 per adversarial review): blank webhook secret fails closed end-to-end (`Settings.secret_configured`, readiness gate, installer/CLI refusal); network names are contractual — `NETWORK_NAME="ephemeral-proxy"` must match the explicit `name:` in docker-compose.yml and Traefik's provider filter, `ephemeral-control` (explicit `name:` equal to `CONTROL_NETWORK_NAME`, `internal: true`) is backend+DB only and previews are stripped from it in `attach_traefik`; harden opt-out (`ephemeral.harden=false`) and compose privilege bypass are gated on server allowlists (`EPHEMERAL_HARDEN_OPTOUT_REPOS`, `EPHEMERAL_COMPOSE_TRUSTED_REPOS`) and fail closed for unknown repos; the compose privilege filter (raw-YAML denylist until Phase B's normalized-model allowlist; cases in test_compose_policy_hardening.py) denies in ANY service of untrusted repos every bind mount, file-backed secrets/configs, `include`/cross-file `extends`, `$` in security keys, out-of-checkout paths, `ports`, host namespaces, caps/devices, and external/named networks — extend it there, never loosen. Every compose/git subprocess must use `_subprocess_env()` (never inherit `os.environ`: compose interpolates it into PR stacks). Naming contract: `preview_scope()` in github.py (`owner-repo-hash6`, lowercase); persist the DB row and commit before any GitHub notification (notifications are best-effort). `EPHEMERAL_TUNNEL_HOST` is interpolated into the backend router rule — a value containing a backtick breaks the rule and silently drops the router. Logging is configured in `app.main` (`LOG_LEVEL`); teardown refuses containers without `ephemeral.preview=true`. Repo-contract tests live in test_network_topology.py / test_backend_image.py; filter probes in test_compose_support.py.

- Phase B pipeline (services/docker.py + github.py): every preview is a compose project plus a backend-generated override file; limits go in `deploy.resources.limits` (Compose refuses to merge `cpus`/`mem_limit` with a user `deploy` block); every compose call gets an empty `--env-file`, so a checkout `.env` never drives interpolation. Traefik static config is the `command:` list in docker-compose.yml (no traefik.yml; Traefik reads one static source). Trust policy lives in `services/policy.py`; a missing/null `head.repo` counts as a fork (fail closed). PR feedback only via `GitHubService.notifier` (StickyNotifier); conftest swaps in LegacyNotifier so unit tests never hit api.github.com.

- Phase C: webhooks only enqueue (`services/jobs.py`); the worker (`services/worker.py`) is the sole caller of create/teardown in production; the reconciler only enqueues. Tests that POST past the signature check need the `queue_db` fixture (tests/queue_helpers.py); installed pytest-asyncio can't run async fixtures. Schema changes need an Alembic revision (`backend/migrations/README.md`) plus a matching model change (drift test). CLI `preview_scope` must stay in sync with `github.preview_scope` (pinned by test_cli_commands.py). `scripts/e2e-local.sh` needs ≥5 GB free and refuses to run beside real previews.

## Current roadmap

- Gap assessment: `docs/history/STATUS-2026-11-23.md`; plan/spec: `docs/history/plans/2026-11-23-v2-production-readiness.md` (finding IDs S*/R*/O* are cross-referenced in commits/tests).
- Live e2e without real GitHub: isolated compose project + mock GitHub API via `GITHUB_API_BASE_URL` (plan §3.3); run it beside an existing stack only with distinct container names, Traefik port, and router names (fixed `container_name`s and the `ephemeral` router name otherwise collide).

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.

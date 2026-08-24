# Project agent memory

This file is the project's committed home for project-intrinsic agent knowledge: build, test, release, architecture, and sharp-edge notes that should travel with the code.

- Add durable project-specific notes here as they are discovered through real work.

## Build & test

- Tests: `cd backend && ../.venv-task/bin/python -m pytest --cov=app --cov-report=term-missing -q` (coverage gate: ≥90% total; currently 95%). The repo ships no lint/typecheck config.
- The checked-in `.venv` is incomplete (no `bin/`); create `.venv-task` via `python3 -m venv .venv-task && .venv-task/bin/pip install -r backend/requirements.txt`.
- Compose changes are validated with `docker compose config -q` from the repo root.

## Sharp edges

- `conftest.py` autouse fixture provides a session-scoped real RSA PEM and resets `app.readiness`; tests that hit `/webhook` depend on it. `readiness.reset_validation()` must be called after mutating GitHub env vars.
- Module-level singletons carry cross-test state: `webhook._background_tasks`, `webhook._seen_deliveries` (replay cache), and the docker `ThreadPoolExecutor` (lifespan shutdown swaps in a fresh pool). Clean them in fixtures or later tests fail with closed-loop/shutdown-pool errors.
- Webhook contract: PR events return **202 + background task** (tracked set, drained on lifespan shutdown); installation/unknown events stay synchronous 200.
- Three audit findings are deliberately BLOCKED by captain decision — do not implement: fail-closed webhook-secret crash behavior (503-not-configured was chosen instead), preview network topology redesign (`NETWORK_NAME="ephemeral"` stays), and the `ephemeral.harden=false` opt-out policy. See firstmate data/ephemeral-{retro,security}-audit reports.

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.

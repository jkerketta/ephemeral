# Ephemeral V1 — Master Validation Checklist

One checklist covering every V1 acceptance criterion end-to-end, for **both**
preview flows (single Dockerfile image and Compose stack). Each step lists the
exact command to run and the expected output. Steps are grouped by where they
can run:

- **[local]** — runnable on any machine with Python/Docker; no GitHub App or
  public webhook endpoint needed. Results from the latest run are recorded in
  the *Recorded results* section at the bottom.
- **[live host]** — needs the deployed stack (`ephemeral start`), a reachable
  Docker daemon, a tunnel (ngrok/cloudflared) pointed at `/webhook`, and a
  GitHub App installed on the test repo. These cannot be executed in CI or a
  sandbox; an operator must run them once before tagging a release.

Legend for the result column: ✅ pass · ❌ fail (file an issue) · ⬜ not run.

---

## 1. Local static and unit checks [local]

| # | Check | Command | Expected | Result |
|---|---|---|---|---|
| 1.1 | Backend test suite + coverage | `cd backend && python -m pytest --cov=app --cov-report=term-missing` | All tests pass; coverage ≥ 90% | |
| 1.2 | Installer script syntax | `bash -n installer/install.sh` | No output (exit 0) | |
| 1.3 | CLI setup script syntax | `bash -n installer/setup-cli.sh` | No output (exit 0) | |
| 1.4 | CLI compiles | `python3 -m py_compile installer/ephemeral-cli.py` | No output (exit 0) | |
| 1.5 | CLI help works | `python3 installer/ephemeral-cli.py --help` | Usage block listing `start`, `stop`, `status`, `logs` | |
| 1.6 | Root compose file valid | `docker compose config -q` (repo root) | No output (exit 0); requires Docker CLI + Compose v2 plugin | |
| 1.7 | Test-app compose file valid | `docker compose config -q` (in `testapp/`) | No output (exit 0) | |
| 1.8 | Landing page renders offline | Open `frontend/index.html` via `file://` in Chrome; DevTools console | Zero console errors; page styled, copy button copies the bare install command | |
| 1.9 | Version bumped | `grep APP_VERSION .env.example backend/app/config.py` | `1.0.0` in both | |

## 2. Installer / CLI smoke [local]

| # | Check | Command | Expected | Result |
|---|---|---|---|---|
| 2.1 | Installer refuses missing Docker cleanly | Temporarily shadow `docker` from PATH, run `./installer/install.sh` | Exits non-zero with platform-specific Docker install guidance | |
| 2.2 | Installer help | `./installer/install.sh --help` | Usage text with `--ci`, env overrides | |
| 2.3 | CLI status without daemon | Shadow docker socket / stop daemon, run `ephemeral status` | Warns it could not query compose; exits 0 | |
| 2.4 | Stack start/stop round-trip | `ephemeral start` then `ephemeral stop` | Start waits for `/health` 200; stop keeps volumes | |

> 2.1–2.4 need a machine where Docker can be manipulated; safe to skip in a
> sandbox as long as 1.2–1.5 passed.

## 3. Single-Dockerfile flow [live host]

Use any repo with only a `Dockerfile` whose app listens on `$PORT`
(default expectation `3000`; the backend injects `PORT`). The regression guard
at the end of [`testing-phase4.md`](./testing-phase4.md) uses the same steps.

| # | Criterion | Steps | Expected |
|---|---|---|---|
| 3.1 | Webhook verified & accepted | `ephemeral logs ephemeral`, open a PR | `PR event: action=opened ...`; HTTP 200 to GitHub; tampered signatures get 401 |
| 3.2 | Build + container up | `docker ps --filter label=ephemeral.preview=true` | One preview container running, image tagged `ephemeral-preview:<sha>` |
| 3.3 | Route live | `curl -s -H 'Host: pr-<n>-<owner><repo>.<domain>' http://localhost/` | App response body |
| 3.4 | Comment posted | Check the PR conversation | Comment with `https://pr-<n>-<owner><repo>.<domain>` |
| 3.5 | Commit status set | `gh api repos/<owner>/<repo>/commits/<sha>/status` | Preview context success/pending |
| 3.6 | Rebuild on push | Push a commit to the PR branch | Old container removed, new one running at same URL, comment/status refreshed |
| 3.7 | Teardown on close | Close/merge the PR | `docker ps -a --filter label=ephemeral.preview=true` shows nothing for this PR; DB row deleted |

## 4. Compose stack flow [live host]

Use [`jkerketta/ephemeral-test-app`](https://github.com/jkerketta/ephemeral-test-app)
(source of truth: [`testapp/`](../../testapp)). Full walkthrough with expected
outputs lives in [`testing-phase4.md`](./testing-phase4.md); summarized:

| # | Criterion | Steps | Expected |
|---|---|---|---|
| 4.1 | Stack detected & brought up | Open PR; `docker compose -p ephemeral-pr-<n>-<owner><repo> ps` | web + db containers under one project |
| 4.2 | Web service routed per-PR | `docker inspect <project>-web-1 --format '{{json .Config.Labels}}' \| jq` | Contains `ephemeral.preview=true`, `ephemeral.pr=<n>`, Traefik Host rule |
| 4.3 | Cross-service DNS kept | `curl https://pr-<n>-<owner><repo>.<domain>/api/todos` | JSON rows (web reached Postgres over compose network) |
| 4.4 | Comment posted with URL | PR conversation | Same `pr-<n>-<owner><repo>.<domain>` URL |
| 4.5 | Rebuild on push | New commit to branch | `down` then fresh `up --build`; URL unchanged |
| 4.6 | Teardown with volume cleanup | Close PR | `docker ps -a --filter label=com.docker.compose.project=$PROJECT` empty; `docker volume ls \| grep $PROJECT` empty; shared `ephemeral` network still exists |

## 5. Concurrency & resilience spot-checks [live host]

| # | Criterion | Steps | Expected |
|---|---|---|---|
| 5.1 | Per-PR lock | Fire two rapid `synchronize` events (two pushes seconds apart) | Serial handling in logs; exactly one final container; no duplicate comments |
| 5.2 | Startup migration guard | Start stack against a pre-Phase-4 DB volume | `stack` column added idempotently; app healthy |

---

## Recorded results

### Run: 2026-08-23 — Phase 6 release validation (sandbox worktree, macOS, no Docker daemon)

Environment: disposable git worktree; Python venv from repo; Docker daemon and
Compose plugin **not available**, so every daemon-dependent check was executed
statically or deferred to §"Requires live host".

| Check | Result | Notes |
|---|---|---|
| 1.1 tests + coverage | ✅ | see exact numbers below |
| 1.2 `bash -n installer/install.sh` | ✅ | clean |
| 1.3 `bash -n installer/setup-cli.sh` | ✅ | clean |
| 1.4 `py_compile installer/ephemeral-cli.py` | ✅ | clean |
| 1.5 CLI `--help` | ✅ | start/stop/status/logs listed |
| 1.6 root `docker compose config -q` | ⚠️ deferred | no Docker CLI/daemon in sandbox — **operator must run on host** |
| 1.7 testapp `docker compose config -q` | ⚠️ deferred | same as above |
| 1.8 landing page offline render | ✅ | `file://` in Chrome, zero console errors; copy button copies bare command (see notes below) |
| 1.9 version = 1.0.0 | ✅ | `backend/app/config.py` default and `.env.example` |

**Test suite:** `pytest --cov=app` — 104 passed in 6.85s, coverage **90%**
(701 statements, 67 missed). Per-module: config 100%, models 100%,
schemas 100%, database 90%, services/docker 94%, services/github 92%,
routers/webhook 89%. (`app/main.py` / `routers/health.py` report 0% because
the ASGI app object is only exercised via the live-host steps; the health
handler itself is covered through router tests.)

**Landing page:** opened `frontend/index.html` over `file://` in Chrome.
Console: zero messages. Accessibility snapshot renders all sections. Clicking
the copy button wrote exactly
`git clone https://github.com/jkerketta/ephemeral.git && cd ephemeral && ./installer/install.sh`
to the clipboard (verified by intercepting `navigator.clipboard.writeText`)
and flipped the label to "Copied!". The copied string matches README §Quick
start and the usage header of `installer/install.sh` verbatim.

### Requires live host (operator checklist)

Nothing in sections 3–5 can be validated without a deployed stack. On your
server, in order:

```sh
# 0. Preconditions
ephemeral start                      # stack healthy
ngrok http 80                        # or cloudflared tunnel --url http://localhost:80
#   → point the GitHub App webhook at https://<tunnel-hostname>/webhook
#   → GitHub App installed on the target repo(s)

# 1. Sanity
curl -s http://localhost/health -H "Host: <TRAEFIK_DOMAIN>"     # {"status":"ok","version":"1.0.0"}
ephemeral status                     # 3 stack containers, 0 previews

# 2. Run §3 (single-image flow), then §4 (compose flow), then §5
```

Also verify once per host:

```sh
docker compose config -q             # §1.6 — repo root
docker compose -f testapp/docker-compose.yml config -q   # §1.7
```

### Findings fixed during this validation pass

1. **Root `docker-compose.yml` did not forward `.env` configuration into the
   backend container.** Compose only uses the project `.env` for
   interpolation; without explicit mapping the container ran with an empty
   `GITHUB_WEBHOOK_SECRET` (every real webhook would 401), no `GITHUB_APP_ID`,
   and the default `TRAEFIK_DOMAIN`. Fixed by interpolating the documented
   variables into the `ephemeral` service `environment:` (defaults preserved),
   so README/installer behavior ("fill in .env → ephemeral start") now holds.
2. **GitHub App private key was unreachable inside the container.** The
   installer stores a *host* path in `.env`, but nothing mounted it, so JWT
   signing would fail at request time. Fixed by bind-mounting the configured
   host key read-only to the container-internal path
   `/app/secrets/github-app.pem` (with a `/dev/null` fallback so the stack
   still starts before the key is configured).
3. **Traefik's backend router ignored `TRAEFIK_DOMAIN`.** The static label
   hardcoded `Host(ephemeral.local)` while `ephemeral start` health-checks
   with the configured domain, breaking custom domains. Fixed by
   interpolating `${TRAEFIK_DOMAIN:-ephemeral.local}` into the router rule.

### Run: 2026-09-16 — live host (macOS arm64, Docker Desktop 4.87 / Engine 29.7.2)

First live-host validation run: full compose-stack flow (§4) against the
deployed stack at `TRAEFIK_DOMAIN=127.0.0.1.sslip.io` with an ngrok tunnel,
using the [`jkerketta/ephemeral-test-app`](https://github.com/jkerketta/ephemeral-test-app)
mirror.

**Compose-flow E2E: PASS** — PR opened → webhook verified (200, signature
checked) → stack built and up under one compose project → web container
recreated with per-PR Traefik labels → preview URL routed and cross-service
DNS worked (web reached Postgres over the compose network) → preview comment
posted to the PR → `synchronize` rebuilt (teardown + fresh `up --build`, URL
unchanged) → PR closed → `down -v` removed every container and volume, the
`ephemeral-proxy` network survived.

**Live bugs found and fixed during this pass:**

1. **Backend image downloads 404'd.** Docker static-archive and compose
   release URLs use uname-style arch names (`x86_64`/`aarch64`), not Go-style
   `TARGETARCH` names (`amd64`/`arm64`). Fixed with an arch mapping in
   `backend/Dockerfile`.
2. **Traefik images failed to start on the arm64 host.** v3.6+/v3.7 arm64
   manifests ship a failing binary; resolved by pinning `v3.7.13` with an
   explicit `platform: linux/amd64` (also required for the Docker 29 API).
3. **Tunnel webhook deliveries 404ed.** Webhooks arrive with the tunnel's
   hostname in the `Host` header, which the single-host router rule never
   matched. Fixed with the dual-hostname
   `Host(TRAEFIK_DOMAIN) || Host(EPHEMERAL_TUNNEL_HOST)` rule on the backend
   router (merged to main by this branch; validated live before that).
4. **Leaked key artifacts.** Local `*.pem` private-key files are now
   gitignored.

Backend test suite on this branch: 235 passed, 95% coverage (`.venv-task`,
`pytest --cov=app --cov-report=term-missing`).

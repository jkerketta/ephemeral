# Ephemeral Live-Host Operator Runbook

Linear, start-to-finish runbook for validating Ephemeral on a real host in one
sitting (~30 minutes). It refines the live-host sections of
[`VALIDATION.md`](./history/VALIDATION.md) (§3 single-image flow, §4 compose flow,
§5 concurrency spot-checks) into an ordered script: every step gives the exact
command, the exact expected output, and a troubleshooting line for the most
likely failure.

Run everything below **on the host**, as a user who can talk to the Docker
daemon. `~` refers to the install checkout (`~/.ephemeral` after the installer,
or your dev clone).

> **Known gaps found during prep (fix before the session).** These are
> documented, not yet fixed:
>
> 1. ~~The `ephemeral` backend container has **no Docker socket mount and no
>    docker CLI**~~ — **fixed**: the image now ships `git`, the Docker CLI,
>    and the Compose v2 plugin, and the stack mounts the daemon socket
>    read-write (Step 0.3 verifies it). If you are upgrading an existing
>    install, run `docker compose build ephemeral` once after pulling.
> 2. Traefik's API/dashboard is not exposed: :8080 is no longer published
>    (it served nothing: `api.dashboard` without `api.insecure` and no
>    `api@internal` router). Add the router label in Step 1.4 if you need it.
>
> Gap 1 is verified automatically by [`scripts/smoke-check.sh`](../scripts/smoke-check.sh).
---

## 0. Prerequisites

| # | Requirement | Minimum | Verify with |
|---|---|---|---|
| P1 | Host OS | Linux (any recent distro) or macOS 13+; x86_64 or arm64 | `uname -a` |
| P2 | Docker Engine + Compose v2 plugin | Engine ≥ 24, Compose ≥ v2.21 (`ps --format` Go templates) | `docker version --format '{{.Server.Version}}' && docker compose version` |
| P3 | Free ports on host | 80 (Traefik web) and 443 (websecure; must be reachable only in `acme` mode); 8080 is not published | `sudo lsof -iTCP:80 -sTCP:LISTEN` → no output |
| P4 | Wildcard DNS for preview hosts | `pr-{n}-{repo}.<domain>` must resolve to the host | see DNS box below |
| P5 | Ephemeral installed & configured | `.env` with `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `GITHUB_WEBHOOK_SECRET`, `TRAEFIK_DOMAIN` set | `grep -c '^GITHUB_APP_ID=..' ~/.ephemeral/.env` → `1` |
| P6 | GitHub App | Webhook URL pointed at your tunnel, subscribed to `pull_request`, installed on the test repos | GitHub App settings page |
| P7 | Ingress for webhooks + previews | `EPHEMERAL_INGRESS` set ([`INGRESS.md`](./INGRESS.md)): `cloudflare-tunnel` (token + public hostnames), `acme` (DNS + ports 80/443), or `local` plus any tunnel to port 80 for webhooks | see Step 0.5 |
| P8 | Test repos | (A) any repo with only a `Dockerfile` whose app listens on `$PORT`; (B) a compose repo — use [`jkerketta/ephemeral-test-app`](https://github.com/jkerketta/ephemeral-test-app), mirrored in [`testapp/`](../testapp) | repos visible to the App installation |

**DNS / wildcard host entry (P4).** Pick ONE:

- *sslip.io trick (zero setup):* make `TRAEFIK_DOMAIN` a wildcard-resolving
  name such as `<host-ip>.sslip.io` (e.g. `203.0.113.10.sslip.io`). Every
  preview hostname `pr-1-ownerrepo.203.0.113.10.sslip.io` then resolves
  automatically, from anywhere. Set it once in `~/.ephemeral/.env`.
- *Manual hosts entries:* add one line per preview to `/etc/hosts`
  (`<host-ip> pr-1-ownerrepo.<domain>`). Works offline but you must add a line
  per PR before opening it — fine for a scripted demo of two known repos.
- *Real wildcard record:* `*.demo.example.com A <host-ip>` if you control DNS.

**Naming used throughout** (matches the backend): previews are served at
`pr-{n}-{sanitized-repo}.<TRAEFIK_DOMAIN>` where `{sanitized-repo}` is the
`owner/repo` string stripped to `[a-zA-Z0-9-]` (slashes, dots, underscores
removed, capped at 64 chars), e.g. `jkerketta/ephemeral-test-app` →
`jkerkettaephemeral-test-app`. Compose projects are named
`ephemeral-pr-{n}-{sanitized-repo}`; single-image containers
`ephemeral-pr-{n}-{sanitized-repo-short}`; preview images `ephemeral-preview:<sha-tag>`.

### Step 0.1 — Docker daemon up

```sh
docker version --format '{{.Server.Version}}'
```

Expected: a bare version string, e.g. `27.3.1`.

If instead you see `Cannot connect to the Docker daemon`: Linux —
`sudo systemctl enable --now docker`; macOS — launch Docker Desktop and wait
until the whale icon stops animating, then re-run.

### Step 0.2 — Ports free

```sh
sudo lsof -nP -iTCP:80 -sTCP:LISTEN || echo "port 80 free"
```

Expected: `port 80 free`.

If instead you see another process listed (often `nginx`/`apache2`):
`sudo systemctl stop nginx apache2` (Linux) or stop the conflicting app;
re-run until free.

### Step 0.3 — Backend can reach Docker

```sh
cd ~/.ephemeral
docker compose exec ephemeral docker version --format '{{.Server.Version}}'
```

Expected: the same version string as Step 0.1 (daemon reachable from inside
the backend container).

If instead you see `OCI runtime exec failed: exec: "docker": executable file not found`:
you are on a pre-upgrade image. Rebuild once so the image picks up the
bundled Docker CLI + Compose plugin and the stack mounts the socket:

```sh
git -C ~/.ephemeral pull --ff-only origin HEAD
docker compose build ephemeral && ephemeral stop && ephemeral start
```

Until rebuilt, Steps 2.x/3.x that depend on the backend orchestrating Docker
will fail even though every other check passes.

### Step 0.4 — Start the stack

```sh
ephemeral start
```

Expected: `==> Starting the Ephemeral stack (traefik, ephemeral, db; ingress=local)...`,
then `✔ Ephemeral is up and healthy (http://ephemeral.local).`
(domain = your `TRAEFIK_DOMAIN`).

If instead you see `Backend did not become healthy within 90s`:
run `ephemeral logs ephemeral` — the two most common causes are the DB not
being ready yet (`database system is ready to accept connections` appears
twice before uvicorn starts) and a bad `DATABASE_URL`. Fix, then
`ephemeral stop && ephemeral start`.

### Step 0.5 — Tunnel up, webhook wired

Follow [`INGRESS.md`](./INGRESS.md) for your `EPHEMERAL_INGRESS` mode. With
`cloudflare-tunnel`, `ephemeral start` already runs cloudflared
(`ephemeral logs cloudflared` shows "Registered tunnel connection"). With
`local`, run any quick tunnel for the webhook:

```sh
cloudflared tunnel --url http://localhost:80   # or: ngrok http 80
```

Expected: a public HTTPS hostname that reaches Traefik on port 80.

Then point the GitHub App webhook at `https://<tunnel-hostname>/webhook`
(App settings → Webhook). Set `EPHEMERAL_TUNNEL_HOST=<tunnel-host>` in
`.env` (hostname only, no backticks — a backtick breaks the Traefik rule),
then recreate the stack: `docker compose up -d` (or `ephemeral stop &&
ephemeral start`). Webhook deliveries arrive with the tunnel's hostname in
the `Host` header, so without this the backend router never matches and
every delivery 404s. If instead a quick tunnel shows a port-in-use error: the
stack isn't holding :80 (it binds via Docker, which doesn't conflict) — some
other process owns it; revisit Step 0.2.

---

## 1. Sanity checks (~3 min)

### Step 1.1 — Backend health through Traefik

```sh
curl -fsS -H 'Host: <TRAEFIK_DOMAIN>' http://localhost/health
```

Expected: `{"status":"ok","version":"1.0.0"}`.

If instead you see `404 page not found`: the Host header doesn't match the
router rule — confirm the value equals `TRAEFIK_DOMAIN` from `.env`
(`grep '^TRAEFIK_DOMAIN' ~/.ephemeral/.env`). If curl fails to connect:
Traefik isn't listening on :80 — `docker ps --filter name=traefik` should show
`0.0.0.0:80->80/tcp`.

### Step 1.2 — Stack state

```sh
ephemeral status
```

Expected: three rows all `Up` (`traefik`, `ephemeral`, `ephemeral-db`),
`Backend health: healthy (/health returned 200)`, and
`0 active preview environment(s)`.

If instead a container shows `Exited`: `docker logs <name>` — for
`ephemeral-db` a stale volume from an old password is the usual cause;
`docker compose down -v` (in `~/.ephemeral`) wipes it (destroys preview DB
state only) then `ephemeral start`.

### Step 1.3 — One-shot automated gate

```sh
bash scripts/smoke-check.sh
```

Expected: **seven** `PASS` lines — stack-up-running, backend-health-via-traefik,
docker-daemon-from-backend, db-reachable-from-backend,
preview-environments-table-queryable, traefik-api-responds, leftover-resource-scan
— and exit code 0. The script fails fast: the first `FAIL` stops the run, so
fix that check's inline remediation hint and re-run.

If instead the run stops early at `FAIL docker-daemon-from-backend` on an
upgraded install: the backend image predates the bundled Docker CLI —
rebuild (`docker compose build ephemeral`, Step 0.3). If it stops at
`FAIL traefik-api-responds`: apply the Step 1.4 note below (Traefik API),
then continue. Use `--with-preview` (Step 4) once the basics pass. This
command replaces manual re-checking for everything except the GitHub
round-trips in §2–§3.

### Step 1.4 — Traefik API reachability *(known gap #2)*

The static config enables the dashboard without an insecure endpoint and
defines no `api@internal` router, and :8080 is no longer published, so the
API is unreachable by default. If you want the API for verification (and
`smoke-check.sh` uses it as a fallback), add to the `ephemeral` service
labels in `docker-compose.yml`:

```yaml
labels:
  - "traefik.http.routers.api.rule=Host(`traefik.<TRAEFIK_DOMAIN>`)"
  - "traefik.http.routers.api.service=api@internal"
```

then `ephemeral stop && ephemeral start`. Expected: `curl -H 'Host:
traefik.<domain>' http://localhost/api/version` returns JSON. Skip this if
you don't need the API — nothing else in this runbook depends on it.

---

## 2. Flow A — single-Dockerfile repo (~10 min)

Use any repo whose root has only a `Dockerfile`; the built app must listen on
`$PORT` (the backend injects `DEFAULT_PORT`, default `3000`).

Throughout, substitute: `<n>` = PR number, `<scope>` =
sanitized full repo name (e.g. `ownerrepo`), `<domain>` = `TRAEFIK_DOMAIN`.

### Step 2.1 — Open the PR

Create branch + PR on test repo (A). Within seconds:

```sh
ephemeral logs ephemeral
```

Expected: `PR event: action=opened repo=<owner>/<name> pr=<n>` followed by
build output lines and `Started container ephemeral-pr-<n>-...`.

If instead the log shows nothing new: the webhook never arrived — check the
tunnel is still alive, the App webhook URL, and *Recent Deliveries* on the
App settings page (redeliver manually to retry). If it shows
`Webhook signature verification failed`: the `X-Hub-Signature-256` didn't
match — re-copy `GITHUB_WEBHOOK_SECRET` into `~/.ephemeral/.env` and
`ephemeral stop && ephemeral start` (tampered requests correctly get HTTP 401).

### Step 2.2 — Container up

```sh
docker ps --filter label=ephemeral.preview=true \
  --format '{{.Names}}\t{{.Status}}\t{{.Image}}'
```

Expected: exactly one row: `ephemeral-pr-<n>-…	Up …	ephemeral-preview:<sha-tag>`.

If instead the list is empty but logs said "Started": the container crashed
at boot — `docker ps -a --filter label=ephemeral.preview=true` shows it with
its exit code; `docker logs <name>` tells why (most common: app ignored
`$PORT`).

### Step 2.3 — Route live

```sh
curl -fsS -H 'Host: pr-<n>-<scope>.<domain>' http://localhost/
```

Expected: the app's response body.

If instead you see `404 page not found`: Traefik has no router for that Host
— `docker inspect ephemeral-pr-<n>-… --format '{{json .Config.Labels}}' | jq`
must contain `traefik.http.routers.preview-<scope>-<n>.rule=Host(...)`;
if the labels look right but routing still 404s, confirm the container is on
the shared proxy network: `docker inspect <name> --format '{{json .NetworkSettings.Networks}}' | jq 'keys'`
must include `ephemeral-proxy`. If DNS fails from your laptop (not via curl on the
host), revisit prerequisite P4.

### Step 2.4 — Comment + commit status

Open the PR conversation.

Expected: a comment containing `https://pr-<n>-<scope>.<domain>`; the latest
commit carries a status/check from the App (pending → success).

If instead there is no comment: `ephemeral logs ephemeral` will show a GitHub
API error — usually an expired/missing installation token (reinstall the App)
or a private-key path problem (`GITHUB_APP_PRIVATE_KEY_PATH` unreadable on the
host).

### Step 2.5 — Rebuild on push

Push one more commit to the PR branch, then:

```sh
docker ps --filter label="ephemeral.pr=<n>" --format '{{.ID}} {{.CreatedAt}}'
```

Expected: one container, created seconds ago; same preview URL; comment/status
refreshed.

If instead you find two containers: the per-(repo,PR) lock serializes events,
so this means the first push never finished its teardown — check logs for
`Failed to stop container` and file an issue.

### Step 2.6 — Teardown on close

Close/merge the PR, then:

```sh
docker ps -a --filter label="ephemeral.pr=<n>" --format '{{.Names}}'
```

Expected: no output.

If instead something remains: run the cleanup one-liner from §5 and check
`ephemeral logs ephemeral` for the `closed` handler error.

---

## 3. Flow B — compose-stack repo via testapp (~12 min)

Use [`jkerketta/ephemeral-test-app`](https://github.com/jkerketta/ephemeral-test-app)
(source of truth [`testapp/`](../testapp)): Next.js + Prisma + Postgres,
web service labelled `ephemeral.web=true`, DB on tmpfs (data is throwaway).

### Step 3.1 — Open the PR, stack comes up

Open a PR on the test-app repo, then:

```sh
PROJECT=ephemeral-pr-<n>-jkerkettaephemeral-test-app
docker compose -p "$PROJECT" ps
```

Expected: two services `running` (`web`, `db`).

If instead `no such project`: the stack wasn't detected — confirm the repo
root contains `compose.yaml`/`compose.yml`/`docker-compose.yml` and the log
line says `Compose project '<name>' up with N containers`. If logs show
`No container with label 'ephemeral.web=true'`: exactly one service in the
compose file must carry that label.

### Step 3.2 — Web container routed, original networks preserved

```sh
docker inspect "$PROJECT"-web-1 --format '{{json .Config.Labels}}' | jq
docker inspect "$PROJECT"-web-1 --format '{{json .NetworkSettings.Networks}}' | jq 'keys'
```

Expected: labels include `ephemeral.preview=true`, `ephemeral.pr=<n>`, and the
`Host(...)` Traefik rule; networks include **both** the project network (so
`db` DNS resolves) and `ephemeral-proxy` — and never `ephemeral-control`
(the backend/Postgres network previews must stay off).

If instead the recreated web container lost its project network: that breaks
cross-service DNS — file an issue; `attach_traefik` is supposed to reconnect
every original network with its aliases.

### Step 3.3 — Route live incl. DB round-trip

```sh
curl -fsS -H "Host: pr-<n>-jkerkettaephemeral-test-app.<domain>" http://localhost/api/todos
```

Expected: JSON array body (`[]` initially).

If instead you get `500` or connection errors from the app: the web container
cannot reach `db` — cross-check Step 3.2's network list. If Traefik returns
`404`, the Host-rule label is missing (Step 3.2).

### Step 3.4 — CRUD through Postgres

Add a todo through the UI at `https://pr-<n>-jkerkettaephemeral-test-app.<domain>`
(or POST to `/api/todos`), toggle it done, reload the page.

Expected: the todo persists across reloads (server-action round-trip through
Postgres), lives on tmpfs so it dies with the PR.

### Step 3.5 — Comment + rebuild on push

The PR gets the same preview-URL comment. Push another commit:

```sh
docker compose -p "$PROJECT" ps
```

Expected: fresh container IDs (down → `up --build` ran again); URL unchanged.

If instead teardown failed mid-rebuild (`Best-effort compose down failed` in
logs): remove leftovers manually with `docker compose -p "$PROJECT" down -v`
and reopen the event by pushing again.

### Step 3.6 — Teardown WITH volume cleanup

Close the PR, then:

```sh
docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Names}}'
docker volume ls --format '{{.Name}}' | grep "$PROJECT"
docker network ls --format '{{.Name}}' | grep "${PROJECT//-/_}"
```

Expected: **no output for all three** — containers gone, volumes gone (this is
`down -v`, mandatory for stacks), compose network gone. The shared
`ephemeral-proxy` network must still exist (other previews / Traefik depend on it):

```sh
docker network ls --format '{{.Name}}' | grep -x ephemeral-proxy
```

Expected: `ephemeral-proxy`.

If instead volumes lingered: teardown fell back to best-effort mode; run the
§5 rollback one-liner and file an issue with the log excerpt.

---

## 4. Optional: fake-preview routing check (no GitHub needed)

Validates Traefik routing end-to-end without any webhook, using
[`scripts/smoke-check.sh`](../scripts/smoke-check.sh):

```sh
bash scripts/smoke-check.sh --with-preview
```

Expected: all base checks PASS, plus `PASS seeded-preview-routing`,
`PASS traefik-api-routers-count`, and `PASS seeded-preview-cleanup` (script
removes its own `whoami` container afterwards).

If instead `seeded-preview-routing` fails: Traefik's docker provider isn't
picking up labels — verify `--providers.docker.network=ephemeral-proxy` in
the `traefik` service's `command:` (docker-compose.yml) matches the network
the fake container was attached to.

---

## 5. Rollback / cleanup — one command back to pre-demo state

Run from `~/.ephemeral` (or the checkout). Removes every preview artifact and
the stack itself, including the Postgres volume:

```sh
cd ~/.ephemeral && docker compose down -v --remove-orphans && docker ps -aq --filter 'label=ephemeral.preview=true' | xargs -r docker rm -f && docker volume ls -q | grep '^ephemeral-pr-' | xargs -r docker volume rm && docker images -q 'ephemeral-preview*' | xargs -r docker rmi -f
```

Verify nothing is left:

```sh
docker ps -a --filter 'label=ephemeral.preview=true'; docker volume ls -q | grep '^ephemeral-pr-'; docker images -q 'ephemeral-preview*'
```

Expected: no output from any of the three.

If instead artifacts still match: they were created under a different project
prefix (e.g. a manual `docker compose -p something`); list with
`docker ps -a | grep ephemeral` and remove by hand. The host is now back to
pre-demo state; `ephemeral start` brings the stack up again whenever needed
(fresh empty DB).

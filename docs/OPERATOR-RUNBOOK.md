# Operator runbook

A start-to-finish check of a live install (about 30 minutes): the stack, the
egress guard, a Dockerfile-only preview, a Compose preview, and cleanup.
Every step gives the command, the expected result, and what to do when it
differs.

Run everything **on the host**, from the Ephemeral checkout (the `ephemeral`
directory the install command cloned), as a user who can use the Docker
daemon. Set up the install first with the [README](../README.md) quick
start.

---

## 0. Prerequisites

| # | Requirement | Check |
|---|---|---|
| P1 | Linux x86_64, dedicated to Ephemeral | `uname -sm` → `Linux x86_64` |
| P2 | Docker Engine ≥ 24, Compose ≥ 2.24, ≥ 20 GB free, ports 80/443 free | `ephemeral preflight` |
| P3 | `.env` configured: `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `GITHUB_WEBHOOK_SECRET`, `TRAEFIK_DOMAIN`, `EPHEMERAL_INGRESS`, `EPHEMERAL_TUNNEL_HOST` | `grep -cE '^(GITHUB_APP_ID\|GITHUB_WEBHOOK_SECRET)=.' .env` → `2` |
| P4 | Preview hostnames resolve to the host or tunnel: `*.<TRAEFIK_DOMAIN>` | [`INGRESS.md`](./INGRESS.md) |
| P5 | GitHub App installed on the test repos, webhook at `https://<EPHEMERAL_TUNNEL_HOST>/webhook` | [`GITHUB-APP.md`](./GITHUB-APP.md) |
| P6 | Test repos: (A) a repo with only a `Dockerfile` whose app listens on `$PORT`; (B) a Compose repo such as [`testapp/`](../testapp) | visible to the App installation |

With `EPHEMERAL_INGRESS=local`, `TRAEFIK_DOMAIN=<host-ip>.sslip.io` makes
every preview hostname resolve without DNS setup, and webhooks need any
tunnel to port 80 ([`INGRESS.md`](./INGRESS.md#local)).

**Names used below** (they match the backend):

- `<scope>` = `<owner>-<repo>-<hash6>`, lowercased, owner and repo cut to 20
  characters each, for example `acme-shop-1a2b3c`.
- Preview hostname: `pr-<n>-<scope>.<TRAEFIK_DOMAIN>`.
- Compose project: `ephemeral-pr-<n>-<scope>`; containers
  `ephemeral-pr-<n>-<scope>-<service>-1`; built images
  `ephemeral-pr-<n>-<scope>-<service>`.
- Networks: `ephemeral-pr-<n>-<scope>_default` (the edge network Traefik
  joins) plus any the repo declares, each on a host bridge `eph<12 hex>`.
- Labels on every preview container: `ephemeral.managed=true`,
  `ephemeral.repo=<owner>/<repo>` (lowercase), `ephemeral.pr=<n>`,
  `ephemeral.sha=<sha>`; the web container also has
  `ephemeral.preview=true`.

### Step 0.1: Start the stack

```sh
ephemeral start
```

Expected: `==> Starting the Ephemeral stack (...)`, then
`✔ Ephemeral is up and healthy (http://<TRAEFIK_DOMAIN>).`

If instead it refuses to start, the message names the missing value (webhook
secret, tunnel token, ACME email, or a backtick in `EPHEMERAL_TUNNEL_HOST`);
fix `.env` and re-run. If it reports `Backend did not become healthy within
90s`, run `ephemeral logs ephemeral`. Common causes: Postgres still
initializing, or a `POSTGRES_PASSWORD` changed after the database volume was
created.

### Step 0.2: Webhooks reach the backend

With `cloudflare-tunnel`, `ephemeral logs cloudflared` shows "Registered
tunnel connection". Then, in the App settings, **Advanced → Recent
Deliveries** shows the `ping` answered with `2xx`.

If instead deliveries get `404`: `EPHEMERAL_TUNNEL_HOST` differs from the host
GitHub delivers to (the backend router matches only it and `TRAEFIK_DOMAIN`).
`401`: the webhook secret in `.env` differs from the App's. `503`: the App ID,
key or secret is missing. After fixing `.env`, run `ephemeral start` and click
**Redeliver**.

---

## 1. Sanity checks (about 5 minutes)

### Step 1.1: Health through Traefik

```sh
curl -fsS -H "Host: $(grep '^TRAEFIK_DOMAIN=' .env | cut -d= -f2)" http://127.0.0.1/health
```

Expected:
`{"status":"ok","version":"0.1.0","webhook":"configured","egress_guard":"active"}`.

If instead `webhook` is `unconfigured`: `GITHUB_WEBHOOK_SECRET` is blank in the
container; set it and run `ephemeral start`. If `egress_guard` is `inactive`,
go to Step 1.4. A `404 page not found` means the `Host` header does not match
`TRAEFIK_DOMAIN`.

### Step 1.2: Stack state

```sh
ephemeral status
```

Expected: `traefik`, `ephemeral`, `ephemeral-db` and `ephemeral-egress-guard`
running (plus `ephemeral-cloudflared` in tunnel mode; the guard shows
`(healthy)`), `Backend health: healthy`, and `0 active preview
environment(s)`.

If instead a container shows `Exited`: `docker logs <name>`.

### Step 1.3: Automated checks

```sh
ephemeral doctor
```

Expected: `PASS` lines for host-disk-free, stack-up-running,
backend-health-via-traefik, docker-daemon-from-backend,
db-reachable-from-backend, preview-environments-table-queryable,
traefik-api-responds and leftover-resource-scan, followed by the host checks
(Docker and Compose versions, disk, ports), and exit code 0. The first `FAIL`
stops the smoke check and prints its fix.

`traefik-api-responds` also passes when the Traefik API is not exposed, which
is the default. `ephemeral doctor --with-preview` additionally routes a
throwaway `traefik/whoami` container through Traefik. Its
`traefik-api-routers-count` check needs the Traefik API, so it fails on a
default install. The stack does not enable Traefik's API or dashboard at all
(no `--api.*` flag), so there is nothing to expose by mistake. If you want it,
a `docker-compose.override.yml` must both re-declare the Traefik `command:`
list with `--api=true` added and add an `api@internal` router label, ideally
behind basic auth.

### Step 1.4: Egress guard

```sh
docker inspect -f '{{.State.Health.Status}}' ephemeral-egress-guard
docker exec ephemeral-egress-guard /app/guard/egress-guard.sh status
sudo iptables -t mangle -S FORWARD | head -2
```

Expected: `healthy`, `active`, and `-A FORWARD -j EPHEMERAL-FWD` as the first
rule (after the `-P FORWARD ACCEPT` policy line).

If instead the guard is unhealthy: `docker logs ephemeral-egress-guard` shows
the failing `iptables` call or an `invalid configuration` line for a bad
`EPHEMERAL_GUARD_*` value. Until it is healthy, previews are not built with
`cloudflare-tunnel` or `acme` ingress
([`SECURITY-MODEL.md`](./SECURITY-MODEL.md#fail-closed-builds)).

### Step 1.5: Readiness and metrics

`/ready` and `/metrics` refuse every request relayed by Traefik, so call them
directly:

```sh
docker exec ephemeral curl -fsS http://127.0.0.1:8000/ready
docker exec ephemeral curl -fsS http://127.0.0.1:8000/metrics | grep '^ephemeral_' | head
```

Expected: `{"status":"ready","db":"ok","docker":"ok","webhook":"configured"}`
and a few `ephemeral_*` metric lines. A Prometheus server scrapes
`http://ephemeral:8000/metrics` from a container on the `ephemeral-proxy`
network; any `X-Forwarded-*`, `X-Real-Ip` or `Forwarded` header, or a
public client address, gets a 404.

---

## 2. Flow A: Dockerfile-only repo (about 10 minutes)

The app must listen on `$PORT` (`DEFAULT_PORT`, default 3000). Below, `<n>`
is the PR number and `<scope>` the repo's scope.

### Step 2.1: Open the PR

Open a PR on repo (A), then:

```sh
ephemeral logs ephemeral
```

Expected: `PR event: action=opened repo=<owner>/<repo> pr=<n>`,
`Queued upsert job ...`, then `Connected Traefik (traefik) to preview network
ephemeral-pr-<n>-<scope>_default` and `Preview ready for pr=<n> ...`. The PR
comment shows **Preview building**, then **Preview ready** with the link.

If instead:

- nothing is logged: the delivery never arrived (Step 0.2);
- `PR event ignored: ... reason=...`: the trust policy skipped it (allowlist,
  draft or fork policy; see [`GITHUB-APP.md`](./GITHUB-APP.md#trust-policy-and-fork-prs));
- the comment says **Preview failed**: its reason and log tail say why.
  `egress guard inactive` → Step 1.4. `host disk low` → free space or lower
  `EPHEMERAL_MIN_FREE_GB`. `preview limit reached` → close a PR or raise
  `EPHEMERAL_MAX_PREVIEWS`. `preview did not become ready` → the app did not
  answer on `$PORT` within `EPHEMERAL_PREVIEW_READY_TIMEOUT`; check
  `ephemeral logs --preview <owner>/<repo> <n>`.

### Step 2.2: Containers and network

```sh
ephemeral previews
docker ps --filter label=ephemeral.pr=<n> --format '{{.Names}}\t{{.Status}}'
docker inspect traefik --format '{{json .NetworkSettings.Networks}}' | jq 'keys'
```

Expected: one `running` row for the PR; one container
`ephemeral-pr-<n>-<scope>-web-1`; Traefik's networks include
`ephemeral-proxy` and `ephemeral-pr-<n>-<scope>_default`.

If instead Traefik is missing the preview network, routing returns 404: run
`ephemeral reconcile`, which reconnects Traefik to every live preview.

### Step 2.3: Route

```sh
curl -fsS -H 'Host: pr-<n>-<scope>.<TRAEFIK_DOMAIN>' http://127.0.0.1/
```

Expected: the app's response. Then open the HTTPS link from the PR comment on
another device.

If instead `404 page not found`: see Step 2.2. If it works with `curl` but
not from outside, check DNS and the tunnel's public hostnames (P4).

### Step 2.4: Push

Push a commit to the PR branch.

Expected: the same comment goes to **Preview building** (it still links the
current preview) and then **Preview ready** for the new SHA; `docker ps
--filter label=ephemeral.pr=<n> --format '{{.Label "ephemeral.sha"}}'` shows
the new SHA. Expect a few seconds of downtime while the container is
replaced.

Push a commit that breaks the build. Expected: **Preview failed** with the
reason, the last log lines and "Last good preview still live", and the
previous version still answers.

### Step 2.5: Close

Close the PR.

Expected within a minute: the comment says **Preview removed**, and

```sh
docker ps -a --filter label=ephemeral.pr=<n> -q
docker network ls --filter name=ephemeral-pr-<n>- -q
```

print nothing.

If instead something remains: `ephemeral jobs` shows the `destroy` job and its
error; `ephemeral destroy <owner>/<repo> <n>` queues another.

---

## 3. Flow B: Compose repo (about 10 minutes)

Use [`testapp/`](../testapp) pushed to a repo of your own: Next.js, Prisma
and Postgres, the web service labeled `ephemeral.web=true`, the database on
tmpfs.

### Step 3.1: Stack up

Open a PR, wait for **Preview ready**, then:

```sh
PROJECT=ephemeral-pr-<n>-<scope>
docker compose -p "$PROJECT" ps
docker inspect "$PROJECT-web-1" --format '{{json .NetworkSettings.Networks}}' | jq 'keys'
```

Expected: `web` and `db` running; the web container's only network is
`<PROJECT>_default`. It is never on `ephemeral-proxy` or `ephemeral-control`.

If instead the comment says the compose project was **rejected by the
preview policy**, the reason names the offending key
([`SECURITY-MODEL.md`](./SECURITY-MODEL.md#compose-privilege-filter)).
`exactly one service must carry the label 'ephemeral.web=true'` means what it
says.

### Step 3.2: Route and database

```sh
curl -fsS -H "Host: pr-<n>-<scope>.<TRAEFIK_DOMAIN>" http://127.0.0.1/api/todos
```

Expected: a JSON array (`[]` at first). Add a todo through the UI and reload:
it persists until the PR closes.

### Step 3.3: Isolation (optional)

From inside the preview, the LAN, cloud metadata and the host must be
unreachable, while the internet works. The web image needs a shell and an
HTTP client; with `wget`:

```sh
docker exec "$PROJECT-web-1" wget -q -T 3 -O /dev/null http://169.254.169.254/ && echo reachable || echo blocked
docker exec "$PROJECT-web-1" wget -q -T 3 -O /dev/null http://<host-lan-ip>/ && echo reachable || echo blocked
docker exec "$PROJECT-web-1" wget -q -T 5 -O /dev/null https://example.com/ && echo reachable || echo blocked
```

Expected: `blocked`, `blocked`, `reachable`. Blocked attempts time out
rather than fail fast. [`E2E.md`](./E2E.md) runs the same probes, including
from a Dockerfile `RUN` step and between two previews.

### Step 3.4: Close

Close the PR, then:

```sh
docker ps -a --filter "label=com.docker.compose.project=$PROJECT" -q
docker volume ls -q | grep "^$PROJECT" || true
docker network ls -q --filter "name=$PROJECT"
docker network ls --format '{{.Name}}' | grep -x ephemeral-proxy
```

Expected: nothing for the first three (containers, volumes and networks are
gone), and `ephemeral-proxy` for the last.

---

## 4. Reboot (optional)

Reboot the host. Expected: Docker restarts the stack (`restart:
unless-stopped`), `ephemeral status` is healthy again, and running previews
come back; the reconciler rebuilds any whose containers are gone and
reconnects Traefik to their networks.

---

## 5. Cleanup

Remove the stack, its data and the guard's firewall rules:

```sh
ephemeral previews                       # destroy what is listed first:
ephemeral destroy <owner>/<repo> <n>     # one per preview
ephemeral stop --purge
docker compose down -v                   # also deletes the Postgres volume
```

`ephemeral stop` alone keeps the volumes and leaves the firewall rules in
place (fail-safe). Check that nothing is left:

```sh
docker ps -a --filter label=ephemeral.managed=true -q
docker network ls -q --filter name=ephemeral-pr-
sudo iptables -t mangle -S | grep EPHEMERAL || echo "no guard rules"
```

Expected: no output from the first two, and `no guard rules`. Remove any
leftover preview by hand with
`docker compose -p ephemeral-pr-<n>-<scope> down -v --rmi local`.

# Local end-to-end harness

`scripts/e2e-local.sh` runs the real backend, Postgres, Traefik and the
egress guard against real Docker, with GitHub replaced by two local
stand-ins:

- `scripts/mock-github.py`: a stdlib HTTP server that answers the REST
  endpoints Ephemeral calls (installation lookup, installation token,
  commit statuses, issue comments, deployments, PR details, collaborator
  permission) and appends every request to a JSONL log. Anything else is
  404. The PR head SHA it reports comes from a state file the harness
  rewrites per scenario.
- `git daemon`: serves a bare repo `e2e/app.git` built from a tiny fixture
  (`python:3.12-alpine` running `python -m http.server $PORT`), with
  `refs/pull/1/head` moved for each scenario. The backend fetches it via
  `GITHUB_GIT_BASE_URL=git://host.docker.internal:<port>`.

The harness only uses the public webhook contract (signed `pull_request`
deliveries, expecting `202`) and observes the outcome through Traefik, the
mock's request log and Docker labels, so it works with either the inline
pipeline or the durable job queue.

## Run it

```sh
scripts/e2e-local.sh
```

Requirements: Docker with compose v2, `git` (with `git daemon`), `python3`,
`curl`, `openssl`, and at least 5 GB free disk (checked first). The first
run builds the backend image (tagged `ephemeral-e2e-backend:local`, also
used by the e2e guard) and pulls `python:3.12-alpine`,
`postgres:16-alpine` and `traefik:v3.7.13`. The isolation scenarios (5-7)
need a Linux Docker host; elsewhere they are reported as `SKIP`
(`E2E_ISOLATION=1` turns a skip into a failure, as in CI).

| Scenario | Pass condition |
|---|---|
| 1 open → ready | `curl -H "Host: <preview host>" http://127.0.0.1:$E2E_PORT/` returns 200 with v1 content within 240 s, and a comment containing "Preview ready" and the SHA |
| 2 push → new content | same URL serves v2, ready comment for the new SHA, container `ephemeral.sha` is the new SHA |
| 3 broken push | comment "Preview failed" for the broken SHA; v2 is still served |
| 4 egress guard active | the e2e guard container is `healthy`, `egress-guard.sh check` passes in it, and `/health` reports `"egress_guard": "active"` |
| 5 build-time egress (W2.2) | a revision whose Dockerfile `RUN` step probes the host's primary IP and the docker0 gateway on the host listener port, `169.254.169.254:80` and the e2e backend's control-network IP, plus `$E2E_PUBLIC_URL`, bakes the results into `/probe.txt`; fetched through Traefik, every private target is `blocked` and the public one `ok` |
| 6 runtime egress (W2.2) | the preview's network uses a bridge named `eph<12 hex>` (contract C1); from inside the running preview (`docker exec`), the host's primary IP, the docker0 gateway and the preview network's own gateway (all on the host listener port), the metadata IP and the backend's control IP are `blocked`, and `$E2E_PUBLIC_URL` is `ok` |
| 7 previews isolated (W2.1) | a second PR gets its own preview; from preview 1, preview 2's container IP and name on port 3000 are `blocked`, while both still serve 200 through Traefik |
| 8 guard stop/purge/restore | stopping the guard leaves its rules in place (`check` still passes in a one-off guard container) and `/health` reports `inactive`; `egress-guard.sh purge` makes `check` fail; starting the guard again makes it `healthy`, restores the rules and `/health` reports `active` |
| 9 close | both PRs are closed; within 120 s no container or volume labeled `ephemeral.managed=true`, `ephemeral.repo=e2e/app`; comment "Preview removed" |

It prints `[PASS]`/`[FAIL]`/`[SKIP]` per scenario and a summary, and exits
non-zero on any failure (the backend's and guard's last log lines are
printed on failure).

### How the egress probes decide

The probe is a small Python script (`probe.py`, written into the temp dir
and into the fixture for scenario 5). A target counts as `blocked` only
when the TCP connect is refused, times out (`$E2E_PROBE_TIMEOUT`, default
3 s) or cannot resolve; any established connection, and any HTTP answer
including an error status, counts as `ok`. A blocked attempt therefore
never looks like a success, and a guard that is missing shows up as `ok`.

To make `blocked` meaningful, the harness starts a host listener
(`python3 -m http.server $E2E_LISTEN_PORT --bind 0.0.0.0`, default
18080, killed on exit) and, in scenario 6, first checks that it answers
from the host and from the unguarded e2e backend container. The fixture
copies a random nonce into the image so the probing `RUN` step is never
served from the build cache.

## Isolation

The harness can run next to a production stack on the same host:

- compose project `ephemeral-e2e`, generated into a temp dir (the root
  `docker-compose.yml` is not used), container names `ephemeral-e2e-*`,
  service names `e2e-*` (no DNS alias clashes on the shared network),
  backend router `ephemeral-e2e` on host `e2e.localhost`;
- Traefik listens on `127.0.0.1:${E2E_PORT:-8089}` and is constrained to
  the e2e backend and `ephemeral.repo=e2e/app` containers;
- its own internal control network `ephemeral-e2e-control` and an
  anonymous Postgres volume;
- `ephemeral-proxy` is shared because the backend hardcodes it. The harness
  creates it if missing (and then removes it on exit) and never deletes it
  if it already existed.
- its own egress guard, `ephemeral-e2e-egress-guard`, with the same
  hardening as the root stack's (host network, only `NET_ADMIN`/`NET_RAW`,
  read-only) and a 5 s re-ensure interval; the e2e backend gets
  `EPHEMERAL_GUARD_CONTAINER=ephemeral-e2e-egress-guard` and
  `EPHEMERAL_TRAEFIK_CONTAINER=ephemeral-e2e-traefik` and starts only
  once the guard is healthy.

Guard rules are host-global (the same `EPHEMERAL-FWD`/`EPHEMERAL-IN`
chains in the mangle table for every guard), so the harness refuses to run
while a container named `ephemeral-egress-guard` exists, with no override:
the two guards would fight and the exit purge would strip the real one.
Before starting, it asks a one-off guard container for the rule `status`;
only if they were `absent` does it purge them on exit. Rules left by an
earlier stack are kept (fail-safe), though the e2e guard rewrites them to
its own configuration while it runs.

The e2e backend talks to the same Docker daemon, so it refuses to start
when containers of other repos with `ephemeral.managed=true` exist (a
reconciler or image sweep in the e2e backend must never see real previews).
Set `E2E_ALLOW_SHARED_DAEMON=1` to override. Image pruning is disabled for
the e2e backend (`EPHEMERAL_IMAGE_RETENTION_DAYS=36500`).

On exit (success, failure or Ctrl-C) it runs
`docker compose -p ephemeral-e2e down -v --rmi local`, purges the guard
rules if it created them, removes `ephemeral-e2e-backend:local` and every
preview project, container, volume, network and image of `e2e/app`, stops
the mock, the git daemon and the host listener, and deletes the temp dir. Build cache is left alone;
reclaim it with `docker builder prune -f --filter until=1h` if needed.

## Knobs

| Variable | Default | Meaning |
|---|---|---|
| `E2E_PORT` | `8089` | host port of the e2e Traefik (bound to 127.0.0.1) |
| `E2E_MIN_FREE_GB` | `5` | disk guard |
| `E2E_READY_TIMEOUT` | `240` | seconds per build scenario |
| `E2E_CLOSE_TIMEOUT` | `120` | seconds for teardown |
| `E2E_BACKEND_TIMEOUT` | `300` | seconds for the stack to become healthy |
| `E2E_KEEP` | `0` | `1` skips cleanup (debugging; clean up by hand afterwards) |
| `E2E_ALLOW_SHARED_DAEMON` | `0` | `1` runs even next to real previews |
| `TRAEFIK_PLATFORM` | `linux/amd64` | same pin as the root compose file |
| `E2E_ISOLATION` | `auto` | `auto` runs scenarios 5-7 on Linux and skips them elsewhere; `1` requires them (a skip fails the run); `0` skips them |
| `E2E_LISTEN_PORT` | `18080` | host listener port probed from the preview and the `RUN` step |
| `E2E_PUBLIC_URL` | `https://example.com` | public endpoint that must stay reachable |
| `E2E_PROBE_TIMEOUT` | `3` | seconds per TCP probe (HTTPS probes get 3x) |

## CI

`.github/workflows/ci.yml` runs the harness in the `e2e` job (after `test`)
on `ubuntu-latest` with `E2E_ISOLATION=1`, where `host.docker.internal`
resolves through the `host-gateway` mapping in the generated compose file.
A follow-up step fails the job if any `EPHEMERAL` rule is left in the
mangle table, and on failure the job prints the firewall and Docker state.
Scenario 5 needs outbound HTTPS from the runner's `RUN` steps and scenario
6 from containers; 169.254.169.254 is the runner's Azure metadata service,
so a broken guard shows up there as `ok`.

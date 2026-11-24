# Local end-to-end harness

`scripts/e2e-local.sh` runs the real backend, Postgres and Traefik against
real Docker, with GitHub replaced by two local stand-ins:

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
run builds the backend image and pulls `python:3.12-alpine`,
`postgres:16-alpine` and `traefik:v3.7.13`.

| Scenario | Pass condition |
|---|---|
| 1 open → ready | `curl -H "Host: <preview host>" http://127.0.0.1:$E2E_PORT/` returns 200 with v1 content within 240 s, and a comment containing "Preview ready" and the SHA |
| 2 push → new content | same URL serves v2, ready comment for the new SHA, container `ephemeral.sha` is the new SHA |
| 3 broken push | comment "Preview failed" for the broken SHA; v2 is still served |
| 4 close | within 120 s no container or volume labeled `ephemeral.managed=true`, `ephemeral.repo=e2e/app`; comment "Preview removed" |

It prints `[PASS]`/`[FAIL]` per scenario and a summary, and exits non-zero
on any failure (the backend's last log lines are printed on failure).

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

The e2e backend talks to the same Docker daemon, so it refuses to start
when containers of other repos with `ephemeral.managed=true` exist (a
reconciler or image sweep in the e2e backend must never see real previews).
Set `E2E_ALLOW_SHARED_DAEMON=1` to override. Image pruning is disabled for
the e2e backend (`EPHEMERAL_IMAGE_RETENTION_DAYS=36500`).

On exit (success, failure or Ctrl-C) it runs
`docker compose -p ephemeral-e2e down -v --rmi local`, removes every preview
project, container, volume, network and image of `e2e/app`, stops the mock
and the git daemon, and deletes the temp dir. Build cache is left alone;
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

## CI

`.github/workflows/ci.yml` runs the harness in the `e2e` job (after `test`)
on `ubuntu-latest`, where `host.docker.internal` resolves through the
`host-gateway` mapping in the generated compose file.

# Ephemeral

**Self-hosted preview environments for GitHub pull requests.** Every PR gets
its own live copy of your app, built on your own server, with an HTTPS link
posted on the PR.

Ephemeral is for self-hosters and small teams who want PR previews for their
own repos without a SaaS bill, and who have a Linux server and a domain. It
works with any app that runs under Docker Compose, or from a single
`Dockerfile`.

> **v0.1.0 is an early release.** Breaking changes may land before 1.0.

## How it works

1. You open a pull request. A GitHub App you own sends the webhook to your
   server.
2. Ephemeral fetches the PR head and builds the repo's Compose stack (or its
   `Dockerfile`) on your server, with resource limits and a hardened
   configuration.
3. One PR comment shows **Building**, then **Ready** with an HTTPS link such
   as `https://pr-42-acme-shop-1a2b3c.example.com`.
4. Every push rebuilds the preview and updates the same comment. A failed
   build shows the reason and the last log lines, and keeps the last good
   preview online.
5. Closing or merging the PR deletes the containers, volumes, networks and
   images.

## Requirements

- A **dedicated Linux x86_64 VM** with 2 vCPU, 4 GB RAM and 40 GB disk,
  running Docker Engine 24+ with Compose 2.24+, plus `git` and `python3`.
  Ubuntu or Debian are tested.
- A **domain on Cloudflare**, for the quick start below. Other ingress modes
  don't need Cloudflare ([`docs/INGRESS.md`](./docs/INGRESS.md)).
- A **GitHub account** (personal or organization) where you can create a
  GitHub App.

### What does it cost?

Ephemeral itself is free (Apache-2.0); there's no hosted service or license
fee. You pay only for wherever you choose to run it:

| Item | Cost |
|---|---|
| The machine | **$0** on a spare always-on Linux box you already own; otherwise a small cloud VM is about **$4–6/month** |
| Public HTTPS | **$0**: Cloudflare Tunnel is free. You need a domain on Cloudflare (about $10/year if you don't have one). `local` mode needs no domain at all |
| GitHub | **$0**: a free account can create the GitHub App |

> [!WARNING]
> **Use a dedicated VM.** Ephemeral builds and runs code from pull requests,
> and its backend controls the Docker socket, which is root-equivalent on the
> host. Don't install it on a laptop or a server that holds anything else.
> Previews are public unless you add basic auth or Cloudflare Access. Read
> [`docs/SECURITY-MODEL.md`](./docs/SECURITY-MODEL.md) before you build PRs
> from forks.

## Quick start (Cloudflare Tunnel)

Below, `example.com` is your Cloudflare zone, previews live under
`*.example.com`, and GitHub delivers webhooks to `ephemeral.example.com`.

1. **Create a tunnel.** In the Cloudflare dashboard, open **Zero Trust →
   Networks → Tunnels → Create a tunnel → Cloudflared**. Copy the token
   (the long string after `--token`); don't run the install command it
   shows. Add two public hostnames, both with service `HTTP` →
   `traefik:80`:
   - `*.example.com` (the previews);
   - `ephemeral.example.com` (the webhook host).

   If Cloudflare didn't create the wildcard DNS record, add a proxied
   `CNAME *` → `<tunnel-id>.cfargotunnel.com`. Cloudflare's free certificate
   covers only one level of subdomain, which is why previews sit directly
   under the zone; for `*.preview.example.com` and other details, see
   [`docs/INGRESS.md`](./docs/INGRESS.md#cloudflare-tunnel-recommended).
2. **Install** on the VM:

   ```bash
   git clone --branch v0.1.0 https://github.com/jkerketta/ephemeral && cd ephemeral && ./installer/install.sh
   ```

   The installer checks the host first (platform, Docker and Compose
   versions, 20 GB free disk, ports 80/443), then asks for these values and
   writes them to `.env` without echoing secrets:

   | Prompt | Answer |
   |---|---|
   | GitHub App ID, private key path | press Enter; `ephemeral init` fills them in |
   | GitHub webhook secret | paste the output of `openssl rand -hex 32`; `ephemeral init` replaces it with the App's own |
   | Preview domain | `example.com` |
   | Ingress mode | `cloudflare-tunnel` |
   | Cloudflare tunnel token | the token from step 1 |
   | Webhook hostname | `ephemeral.example.com` |

   It also puts the `ephemeral` CLI on your `PATH`.
3. **Create the GitHub App:**

   ```bash
   ephemeral init                 # personal account
   ephemeral init --org acme      # organization
   ```

   `init` opens a browser on a local page that sends a pre-filled App
   manifest to GitHub. Click **Create GitHub App**, and the CLI saves the App
   ID, webhook secret and private key. On a headless VM, run
   `ephemeral init --no-browser --port 8765`, forward the port from your
   machine with `ssh -L 8765:127.0.0.1:8765 <you>@<vm>` (init prints the
   exact command), then open `http://127.0.0.1:8765/`.
   The manual steps are in [`docs/GITHUB-APP.md`](./docs/GITHUB-APP.md).
4. **Install the App** on the repos that should get previews (open the
   printed `.../installations/new` link and choose **Only select
   repositories**).
5. **Start** the stack and check it:

   ```bash
   ephemeral start
   ephemeral doctor
   ```

   `start` runs Traefik, the backend, Postgres, cloudflared and the egress
   guard, and waits until the backend is healthy.
6. **Open a pull request** on one of those repos. The comment appears within
   seconds and turns to **Ready** when the preview answers.

The repo needs a compose file with one service labeled
`ephemeral.web=true`, or a root `Dockerfile`. See
[Preparing a repository](#preparing-a-repository).

## Other ingress modes

`EPHEMERAL_INGRESS` decides how reviewers reach previews
([`docs/INGRESS.md`](./docs/INGRESS.md)):

| Mode | Preview links | Use when |
|---|---|---|
| `cloudflare-tunnel` | `https://…`, TLS at Cloudflare | behind NAT, no open ports (recommended) |
| `acme` | `https://…`, Let's Encrypt via Traefik | a public host with ports 80 and 443 open |
| `local` | `http://…` | one machine or a LAN, e.g. `TRAEFIK_DOMAIN=127.0.0.1.sslip.io` |

With `cloudflare-tunnel` or `acme`, protect previews with Cloudflare Access or
`EPHEMERAL_PREVIEW_BASIC_AUTH`
([`docs/INGRESS.md`](./docs/INGRESS.md#preview-access-control)).

## Preparing a repository

Ephemeral looks at the root of the PR's checkout:

1. **A compose file**, the first of `compose.yaml`, `compose.yml` and
   `docker-compose.yml`. Exactly one service must carry the label
   `ephemeral.web=true`. That service is routed, and every other service
   (databases, workers) runs beside it:

   ```yaml
   services:
     web:
       build: .
       labels:
         ephemeral.web: "true"
         ephemeral.port: "3000"   # optional
       environment:
         DATABASE_URL: postgresql://app:app@db:5432/app
     db:
       image: postgres:16-alpine
       environment:
         POSTGRES_USER: app
         POSTGRES_PASSWORD: app
   ```

   The routed port is the `ephemeral.port` label, else the lowest `expose`
   port, else `DEFAULT_PORT` (3000). The web service can't use
   `network_mode`.
2. **Otherwise a `Dockerfile`.** Ephemeral builds it as a single `web`
   service with `PORT=3000` (`DEFAULT_PORT`) set, so the app must listen on
   `$PORT`.
3. Neither: the build fails with "no compose file or Dockerfile in
   repository root".

What Ephemeral changes in the stack:

- Every service gets all capabilities dropped, `no-new-privileges`, CPU,
  memory and process limits (`EPHEMERAL_PREVIEW_CPUS`/`MEMORY`/`PIDS`; a
  service may ask for less), no published host ports, and
  `restart: unless-stopped`.
- The web service gets a read-only root filesystem with a 64 MB tmpfs on
  `/tmp`. Write anywhere else through a named volume.
- Compose files of repos that aren't on `EPHEMERAL_COMPOSE_TRUSTED_REPOS`
  must pass the privilege filter. It rejects bind mounts, host namespaces,
  added capabilities and devices, published ports, `secrets`/`configs`,
  external networks and more; the full list is in
  [`docs/SECURITY-MODEL.md`](./docs/SECURITY-MODEL.md#compose-privilege-filter).
- A `.env` file in the checkout is never used for interpolation.
- The preview is ready when `docker compose up --wait` succeeds (so
  healthchecks count) and the web service answers HTTP through Traefik with
  a status below 500, within `EPHEMERAL_PREVIEW_READY_TIMEOUT` (180 s).

A working example is [`testapp/`](./testapp) (Next.js, Prisma and Postgres).

## Trust policy and forks

Only PRs that pass the server-side policy are built. Other events are
acknowledged and ignored, with a log line.

- `EPHEMERAL_ALLOWED_OWNERS` and `EPHEMERAL_ALLOWED_REPOS` limit which repos
  are built. Both are empty by default, which allows every repo the App is
  installed on.
- Fork PRs follow `EPHEMERAL_FORK_PRS`: `label` (default), `deny` or
  `allow`. Under `label`, a fork PR builds only while it carries the
  `ephemeral:preview` label. Before **every** build, Ephemeral checks
  through GitHub's API that the label's most recent add came from someone
  with write, maintain or admin access. Approval persists across pushes,
  so review each new push or remove the label; removing it destroys the
  preview.
- Drafts are skipped (`EPHEMERAL_SKIP_DRAFTS=true`).

Details: [`docs/GITHUB-APP.md`](./docs/GITHUB-APP.md#trust-policy-and-fork-prs)
and [`docs/SECURITY-MODEL.md`](./docs/SECURITY-MODEL.md#fork-policy).

## CLI reference

Run `ephemeral --help` or `ephemeral <command> --help` for details.

| Command | What it does |
|---|---|
| `ephemeral init [--org ORG] [--name NAME] [--webhook-host HOST] [--url URL] [--no-browser]` | Create the GitHub App via the manifest flow and write `.env` and `secrets/github-app.pem` |
| `ephemeral start [--build]` | Start the stack and wait for `/health`. Also applies `.env` changes to a running stack. Refuses to start without a webhook secret, or without the tunnel token or ACME email the ingress mode needs. |
| `ephemeral stop [--purge]` | Stop the stack and keep its volumes. The egress guard's firewall rules stay in place (fail-safe); `--purge` removes them too. |
| `ephemeral status` | Container states, backend health and running preview containers |
| `ephemeral logs [SERVICE]` | Follow the stack's logs, or one service's: `traefik`, `ephemeral`, `db`, `cloudflared` (other compose service names, such as `egress-guard`, are passed through with a warning) |
| `ephemeral logs --preview OWNER/REPO N` | Follow one preview's compose logs |
| `ephemeral previews [--json]` | List previews from the backend database |
| `ephemeral destroy OWNER/REPO N` | Queue the teardown of one preview |
| `ephemeral rebuild OWNER/REPO N` | Queue a rebuild of one preview at its recorded commit |
| `ephemeral jobs [--json] [--limit N]` | List recent queue jobs |
| `ephemeral reconcile` | Run one reconciler pass now |
| `ephemeral update [--to vX.Y.Z] [--pre]` | Move to the latest release tag, or the one given, pull its images and restart |
| `ephemeral doctor [--json] [--with-preview]` | Live-host smoke check (`scripts/smoke-check.sh`), then host checks |
| `ephemeral preflight [--only host\|ports] [--warn-only] [--non-interactive]` | Host requirement checks (the installer runs them) |
| `ephemeral install-command` | Print the canonical install command for this version |
| `ephemeral --version` | Print this checkout's version |

The CLI uses `docker-compose.yml`, plus `docker-compose.dev.yml` in dev mode,
plus `docker-compose.override.yml` when that file exists (your local
overrides).

## Configuration

Everything is set in `.env` in the checkout; `.env.example` documents each
variable. [`docs/CONFIGURATION.md`](./docs/CONFIGURATION.md) lists every
setting with its default, and says which ones need a
`docker-compose.override.yml` to reach the backend. After editing `.env`,
run `ephemeral start`.

## Upgrading

```bash
ephemeral update                 # latest release
ephemeral update --to v0.1.1     # a specific release
```

`update` refuses to run with local changes to tracked files. It fetches the
release tags, checks out the target (detached HEAD), pulls its images,
writes `EPHEMERAL_VERSION` to `.env`, restarts and waits for health.
Database migrations run when the backend starts. If the pull fails, the
previous checkout is restored and the running stack is untouched. Downgrades
are allowed with `--to`, but migrations are not reversed. See
[`CHANGELOG.md`](./CHANGELOG.md) before upgrading.

## Known limitations

- **Platform.** Linux x86_64 is the supported platform. macOS and Windows
  through Docker Desktop are best effort, for evaluation and development:
  the egress guard's rules land in Docker Desktop's VM, so the network
  isolation guarantee doesn't apply. Don't build untrusted fork PRs there.
  arm64 isn't supported.
- **One host.** The backend, the database and every preview run on a single
  Docker host. There is no multi-host or Kubernetes mode.
- **No per-repo secrets yet.** Apps that need environment variables or
  secrets they can't get from their own compose file won't start.
- **A push causes a short outage.** The new images are built while the old
  preview keeps serving, then `docker compose up` replaces the changed
  containers. A stack that builds but then fails to start replaces the last
  good preview.
- **Previews are public** unless you set `EPHEMERAL_PREVIEW_BASIC_AUTH` or put
  Cloudflare Access in front of them. Preview hostnames are predictable.
- **Caps.** At most `EPHEMERAL_MAX_PREVIEWS` (10) previews build or run at
  once; new PRs over the cap get a comment instead of a preview. Builds are
  refused while the disk has less than `EPHEMERAL_MIN_FREE_GB` (10 GB) free.
  The default disk guard path is the backend container's own filesystem,
  not Docker's data root ([`docs/CONFIGURATION.md`](./docs/CONFIGURATION.md)).
  Idle previews are destroyed after `EPHEMERAL_PREVIEW_TTL_HOURS` (168).
- **Hardened containers.** Every service runs without Linux capabilities
  and the web service's root filesystem is read-only. Images that change
  user or file ownership at startup may need `user:` set, and apps that
  write outside `/tmp` need a named volume.
- **Fail-closed builds.** With `cloudflare-tunnel` or `acme`, nothing builds
  while the egress guard is unhealthy, and a fork-label check that can't
  reach GitHub's API refuses the build. Push again to retry.
- **The guard also restricts the host's default bridge.** Every container on
  `docker0` loses access to the LAN and the host, not just Ephemeral's
  builds: one more reason for a dedicated host.

## Development

See [`CONTRIBUTING.md`](./CONTRIBUTING.md) for the dev setup, the test and
lint gates, and the commit style. A checkout that isn't on a release tag runs
in dev mode: the CLI adds `docker-compose.dev.yml` and builds the backend from
`./backend` instead of pulling the release image (`EPHEMERAL_DEV=0|1`
overrides that). The end-to-end harness is described in
[`docs/E2E.md`](./docs/E2E.md).

| Path | Contents |
|---|---|
| `backend/` | FastAPI service: webhook, job queue and worker, reconciler, Docker and GitHub clients, egress guard script |
| `installer/` | `install.sh` and the `ephemeral` CLI |
| `frontend/` | Static landing page |
| `docker-compose.yml` | The stack: Traefik, backend, Postgres, egress guard, and cloudflared (profile `cloudflare`) |
| `testapp/` | Sample Compose app (Next.js, Prisma, Postgres) |
| `docs/` | User docs; `docs/history/` holds design records |

## Documentation

- [`docs/SECURITY-MODEL.md`](./docs/SECURITY-MODEL.md): what PR code can and
  can't do, and why you need a dedicated VM
- [`docs/GITHUB-APP.md`](./docs/GITHUB-APP.md): the GitHub App, its
  permissions and the fork policy
- [`docs/INGRESS.md`](./docs/INGRESS.md): Cloudflare Tunnel, ACME, local, and
  preview access control
- [`docs/CONFIGURATION.md`](./docs/CONFIGURATION.md): every setting
- [`docs/OPERATOR-RUNBOOK.md`](./docs/OPERATOR-RUNBOOK.md): checking a live
  install step by step, and troubleshooting
- [`docs/E2E.md`](./docs/E2E.md): the local end-to-end harness
- [`SECURITY.md`](./SECURITY.md): reporting a vulnerability
- [`CHANGELOG.md`](./CHANGELOG.md)

## License

Ephemeral is licensed under the [Apache License 2.0](./LICENSE).

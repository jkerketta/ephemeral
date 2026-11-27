# Security model

Ephemeral builds and runs **code from pull requests** on your server. That is
the product. This page explains what that means for you, what Ephemeral does to
contain it, and what it does not. It describes v0.1.0.

## The short version

- Run Ephemeral on a **dedicated VM** that holds nothing you care about.
- The backend controls the Docker socket, which is effectively **root on the
  host**.
- PR code is contained by several layers: a compose privilege filter, hardened
  containers, a network per preview, and a host firewall (the egress guard).
  Still treat every preview as untrusted code.
- With a public ingress, previews are **not built** while the egress guard is
  unhealthy, unless you explicitly opt out.
- Fork PRs build only after someone with write access labels them, and that
  is re-checked before every build.
- Previews are **public** unless you turn on basic auth or Cloudflare Access.
- Linux x86_64 is the supported platform. On macOS and Windows (Docker
  Desktop) the network isolation guarantee does not apply.

## Trust boundaries

| Party | Trusted? | Notes |
| --- | --- | --- |
| Operator (you) | Fully | Owns the host, `.env`, the GitHub App key and the Docker socket |
| Ephemeral backend | Trusted | Holds the Docker socket, the GitHub App private key and the database |
| PR author, same repo | Semi-trusted | Anyone who can push a branch to an installed repo can run code on your preview host |
| PR author, fork | Untrusted | Gated by the [fork policy](#fork-policy) |
| Visitors to a preview | Untrusted | Can reach whatever the preview serves |

## The Docker socket

The backend talks to Docker to build and run previews. Access to the Docker
socket is equivalent to root on the host: anyone who can drive it can mount the
host filesystem or start a privileged container. Consequently:

- Use a **dedicated VM or server**, not a laptop or a machine that hosts other
  workloads or credentials. The installer warns once when the host does not
  look dedicated (a desktop session, or other containers running).
- Keep the backend's own attack surface small. Its only public routes are
  `/webhook` and `/health`, reached through Traefik:
  - every webhook must carry a valid `X-Hub-Signature-256`; a blank
    `GITHUB_WEBHOOK_SECRET` fails closed (`/webhook` answers 503, and
    `ephemeral start` refuses to run; the installer accepts a blank secret
    only while no GitHub App is configured, because `ephemeral init` then
    creates both);
  - bodies are capped at 1 MiB; `X-GitHub-Delivery` is required (400
    without it), and a replayed delivery ID or a replayed signed body
    under a new ID is refused (409). GitHub signs no timestamp, so replay
    protection lasts as long as the 24 h delivery retention;
  - `/ready` and `/metrics` are internal-only (see
    [Backend endpoints](#backend-endpoints)).
- Anyone who compromises the backend owns the host. That is outside what
  Ephemeral can mitigate.

## What PR code can and cannot do

PR code runs inside containers built from the PR's Compose file or
Dockerfile. Ephemeral applies the controls below on the server side,
regardless of what the PR asks for.

### Compose privilege filter

A repo with only a `Dockerfile` gets a generated one-service compose file, so
every preview goes through the same checks. For repos that are **not** on
`EPHEMERAL_COMPOSE_TRUSTED_REPOS`, the stack is checked twice before anything
is built.

**Pass 1, the raw YAML** (before Compose resolves includes or variables). In
any service, sidecars included, it rejects:

- bind mounts of any kind (absolute or relative; the Docker socket and `/`
  included) and mount types other than named volumes and tmpfs;
- `privileged`, `oom_kill_disable`, added capabilities (`cap_add`), `devices`
  and device reservations, `gpus`, `sysctls`, `runtime`, `cgroup_parent`,
  `device_cgroup_rules`, `volumes_from` and `external_links`;
- host namespaces: `pid` other than `private`; `ipc` other than `private`,
  `none` or another service in the file; any `uts` or `userns_mode`; `cgroup`
  other than `private`; `network_mode` other than `none` or another service
  in the file;
- published `ports`;
- `security_opt` other than `no-new-privileges`;
- `secrets` and `configs`, at top level or per service;
- `include` and `extends` from another file;
- `env_file`, build context and Dockerfile paths that resolve outside the
  checkout (symlinks followed), and the build options `additional_contexts`,
  `network`, `privileged`, `entitlements`, `secrets`, `ssh` and
  `extra_hosts`;
- `$` interpolation in security-relevant keys (`privileged`, `network_mode`,
  `volumes`, `ports`, `build`, `deploy` and similar), whose real value would
  only be known after the check;
- networks and volumes that are external, explicitly named, use a
  non-default driver or driver options, and service networks that are not
  declared in the file.

**Pass 2, an allowlist** over the normalized project
(`docker compose config --format json`, with variables interpolated and
paths resolved). Anything not explicitly allowed is rejected, including:

- unknown top-level, service, build, network and volume keys;
- network and volume names that escape the project's scope, and custom IPAM;
- labels starting with `traefik.` or `com.docker.compose.`, and `ephemeral.`
  labels other than `ephemeral.web`, `ephemeral.port` and `ephemeral.harden`
  (so a PR cannot claim another preview's hostname or ownership labels),
  in service labels and in `build.labels`;
- image references that name this server's local or infrastructure images
  (`ephemeral-*`, which covers other previews' builds, the backend image
  and `EPHEMERAL_IMAGE`, `traefik*`, `cloudflare/cloudflared`) or a
  `localhost`/IP-literal registry;
- more than `EPHEMERAL_MAX_SERVICES` services (default 20);
- `deploy` settings other than `resources.limits` for memory, CPUs and
  processes, and limits above the server maximums;
- `shm_size` above 256 MB, a negative `oom_score_adj`, `extra_hosts` entries
  pointing at `host-gateway`, and `cache_from` sources other than registries.

Compose interpolation never reads the checkout's `.env` (every compose call
gets an empty `--env-file`), and compose and git run with a minimal
environment, so a PR cannot read the backend's secrets through `${VAR}`. The
GitHub token used to fetch the PR is minted for that one repository with
read-only `contents` permission, passed only through git's environment and
scrubbed from error messages.

Repos on `EPHEMERAL_COMPOSE_TRUSTED_REPOS` skip both passes for PRs from
branches of the repo itself, which gives anyone who can push to them root on
the host. Only list repos whose every pusher you would trust with that. Fork
PRs are always filtered, even on a trusted repo.

### Images and labels

The override names every built image `<project>-<service>`, whatever the
compose file says, so a PR can never tag its build as the backend, Traefik or
another preview's image; builds run with `--pull`. Services that do not build
get `pull_policy: always`, so an image planted in the local store is never
run. Before any container is created or replaced, the backend reads the
labels of every image the revision will run (Dockerfile `LABEL`s, base image
labels and `build.labels` included) and refuses the revision if any
`traefik.*` or Ephemeral-owned `ephemeral.*` label is not one it set itself;
sidecars always get `traefik.enable=false`. The previous preview keeps
serving. It then creates the containers without starting them, checks their
effective labels the same way (a mismatch takes the project down and fails
the preview), and only then starts them.

### Isolated builders

With `EPHEMERAL_BUILDER=isolated` (the default), each repository's previews
build in their own BuildKit container (`docker buildx` `docker-container`
driver, `ephemeral-b-<scope>`) on the `ephemeral-build` bridge (`ephbuild0`),
not in the daemon's embedded BuildKit. Every build-time fetch (`ADD <url>`,
base-image pulls, `# syntax=` frontends, `RUN` steps) therefore leaves through
a bridge the egress guard filters, `FROM` never resolves from the host's
local image store, and build caches are never shared between repositories.
Idle builders are removed by the reconciler. `EPHEMERAL_BUILDER=daemon`
restores the embedded builder and logs a warning on every build: its fetches
come from the host network and are not filtered.

### Hardened containers

A generated override file, applied last, sets on **every** service: all
capabilities dropped, `no-new-privileges`, memory, CPU and process limits
(`EPHEMERAL_PREVIEW_MEMORY`/`CPUS`/`PIDS`; a PR may only lower them), no
published host ports, ownership labels, and a restart policy. The web service
also gets a read-only root filesystem with a 64 MB tmpfs on `/tmp`. The
`ephemeral.harden=false` label on the web service removes only the read-only
root filesystem and the `/tmp` tmpfs, and only for same-repo PRs of repos on
`EPHEMERAL_HARDEN_OPTOUT_REPOS`; for everyone else, forks included, it is
ignored. The other
controls always apply.

### Per-preview networks

Every network of a preview's compose project gets a project-scoped name and
a host bridge named `eph<12 hex>`, so previews never share a network and the
egress guard can find them.

- The web service sits on its project's `default` network (its edge
  network). After `docker compose up`, the backend connects the Traefik
  container (`EPHEMERAL_TRAEFIK_CONTAINER`) to that network; it disconnects
  Traefik before every teardown and while `up` recreates the stack. The
  reconciler reconnects Traefik if it was recreated.
- Previews never join the shared `ephemeral-proxy` network, which only
  Traefik, the backend and cloudflared use, nor `ephemeral-control`, an
  internal network for the backend and Postgres.
- Traffic between two preview networks is dropped by Docker's own network
  isolation. A preview can still reach another preview, or the backend's
  public routes, **through Traefik by hostname**, exactly like any visitor on
  the internet.

### Egress guard

The `egress-guard` service (container `ephemeral-egress-guard`,
`backend/guard/egress-guard.sh`) installs host firewall rules that stop
preview containers and image builds from reaching your network.

- **Placement.** Dedicated chains `EPHEMERAL-FWD` and `EPHEMERAL-IN` in the
  **mangle** table, jumped from rule 1 of `FORWARD` and `INPUT`. The mangle
  table is evaluated before the filter table, so Docker's own `ACCEPT` rules,
  ufw and firewalld cannot pre-empt them. Blocked attempts are dropped, so
  they time out rather than fail fast.
- **Scope.** New connections that arrive from the preview bridges (`eph+`,
  which includes the isolated builders' `ephbuild0`) and from the default
  `docker0` bridge, which the daemon's embedded BuildKit uses for `RUN` steps
  under `EPHEMERAL_BUILDER=daemon`.
  Replies to allowed connections pass.
- **Forwarded traffic is dropped** to 10.0.0.0/8, 172.16.0.0/12,
  192.168.0.0/16, 169.254.0.0/16 (link-local, including the
  169.254.169.254 metadata service), 100.64.0.0/10 (carrier-grade NAT) and
  168.63.129.16 (Azure WireServer). Rules match the conntrack **original**
  destination, so a hairpin to the host's public IP that Docker rewrites to
  Traefik is judged by the public IP and allowed. Traffic within one preview
  network (the web service talking to its own database) is not affected:
  only bridged frames within one guarded bridge are exempt, so routed
  traffic from one preview network to another is dropped too (falling
  back to an interface-pair exemption, logged, where the iptables
  `physdev` match is unavailable). Packets conntrack marks INVALID are
  dropped to the blocked ranges and to the host.
- **Connections to the host itself** (`INPUT`) are dropped, whatever address
  is used.
- **Exceptions:** DNS (TCP and UDP port 53) is allowed by default
  (`EPHEMERAL_GUARD_ALLOW_DNS`), to any address unless
  `EPHEMERAL_GUARD_DNS_SERVERS` lists the resolvers (an open port 53 lets
  PR code reach LAN hosts that listen on it); `EPHEMERAL_GUARD_ALLOW_CIDRS` allows chosen
  forwarded destinations, never the host; `EPHEMERAL_GUARD_ALLOW_HOST_TCP_PORTS`
  allows chosen host ports. With Docker's default userland proxy, a preview
  that calls the host's public IP goes through `INPUT` and is dropped unless
  you set it to `80 443`.
- **IPv6.** When `ip6tables` works, previews and builds get no forwarded
  IPv6 at all, and no new IPv6 connections to the host.
- **Lifecycle.** The guard re-checks the rules every
  `EPHEMERAL_GUARD_INTERVAL` seconds (30) and reinstalls missing or changed
  ones. The rules **stay in place when the guard stops** (fail-safe);
  `ephemeral stop --purge` removes them: it stops the guard (a running guard
  would reinstall them), runs the guard's `purge` in a one-off container,
  then takes the stack down.
- **The guard's own privileges:** host networking, `NET_ADMIN` and `NET_RAW`
  only, read-only root filesystem, no Docker socket and no host files.
- **Health.** The Docker healthcheck runs `egress-guard.sh check`, which
  passes only when every rule and jump is in place.
- **Side effect.** Every container on the host's default bridge, not only
  Ephemeral's builds, loses access to the LAN and the host. That is one more
  reason for a dedicated host.

The variables are listed in
[CONFIGURATION.md](./CONFIGURATION.md#egress-guard).

### Fail-closed builds

Before every build, after recording it as `building`, the backend checks in
this order: free disk (`EPHEMERAL_MIN_FREE_GB`), the egress guard, the fork
authorization, and the preview cap. A failed check refuses the build with a
reason on the PR.

The guard counts as **active** only when its container is running and its
healthcheck reports `healthy`. A missing container, a stopped or unhealthy
one, or a Docker API error or timeout counts as inactive. When it is
inactive:

- with `EPHEMERAL_INGRESS=local`, the build goes ahead with a warning in the
  log;
- with any other ingress (an invalid value counts as non-local), the build
  is **refused**;
- `EPHEMERAL_ALLOW_UNGUARDED=true` builds anyway and logs a warning for every
  build. That removes the network isolation guarantee, so only do it on a
  host that has no sensitive neighbours.

`/health` reports the state as `egress_guard`: `active`, `inactive`, or
`unguarded` (inactive with `EPHEMERAL_ALLOW_UNGUARDED=true`).

### Backend endpoints

- `/health` is public: status, version, whether the webhook secret is
  configured, and the guard state.
- `/ready` and `/metrics` answer 404 to any request that carries a
  `Forwarded`, `X-Forwarded-*` or `X-Real-Ip` header, and to any client that
  is not on a private or loopback address. Traefik adds those headers to
  every request it relays, and previews can reach Traefik, so neither
  endpoint is reachable through Traefik. Scrape them directly at
  `http://ephemeral:8000` from a container on the `ephemeral-proxy`
  network, or with `docker exec ephemeral`.

### What PR code can still do

It can use the CPU, memory, processes and disk it is allowed; make outbound
requests to the public internet and to any DNS resolver; serve any content on
its preview URL; reach other previews and the backend's public routes through
Traefik by hostname; and attack anything on the internet from your IP. It can
read its own build arguments and any environment variables in its compose
file.

## Fork policy

Pull requests from forks are untrusted. A PR whose head repository is missing
(a deleted fork) counts as a fork. `EPHEMERAL_FORK_PRS` decides:

- `deny`: fork PRs are never built.
- `label` (default): a fork PR builds only while it carries the
  `ephemeral:preview` label (`EPHEMERAL_FORK_LABEL`).
- `allow`: every fork PR builds. Anyone on GitHub can then run code on your
  host by opening a PR. Unknown values mean `deny`.

Under `label`, the check that matters runs **before every build**, whatever
triggered it (a push, the label, a reconciler or admin rebuild):

1. Ephemeral fetches the PR from GitHub to learn whether it comes from a fork
   and which labels it has now. The label must still be on the PR.
2. From the PR's issue events, it takes the most recent `labeled` or
   `unlabeled` event for the label, ordered by time and event ID. It must be
   `labeled`, by an account that still exists.
3. That account must have **write, maintain or admin** access to the repo
   (collaborator permission API). A label added by a triage-level user, or by
   anyone without write access, never builds.

Any GitHub API error in these steps refuses the build; push again to retry.
The PR lookup in step 1 runs for same-repo PRs too, so a GitHub outage
refuses those builds as well.

Approval is by label, so it **persists across pushes**: new commits to a
labeled fork PR are built without a new approval. Review each push to a
labeled fork, and remove the label if you stop trusting it. **Removing the
label** destroys the preview and stops future builds.

## Previews are public by default

A preview URL is reachable by anyone who knows or guesses it, on the public
internet if you use a tunnel or public DNS. Hostnames are derived from the
repo name and PR number, so they are not secret. Do not put real data in
previews. Turn on **basic auth** or **Cloudflare Access** (see
[INGRESS.md](./INGRESS.md#preview-access-control)) to restrict access; the
backend logs a warning at the first webhook when a public ingress has
neither.

## Platform support

Linux x86_64 (Ubuntu or Debian) is the supported platform and is tested
before each release. macOS and Windows through Docker Desktop are **best
effort**, for evaluation and development only: the egress guard's rules land
in Docker Desktop's VM rather than on the machine itself, so the isolation
guarantee does not apply. Do not build untrusted fork PRs there. The
installer warns about this on any other platform.

## Out of scope

Ephemeral does not defend against:

- **A malicious operator** or anyone with access to the host, its `.env` or the
  Docker socket.
- **Kernel or container-runtime escapes.** Containers share the host kernel;
  a vulnerability in the kernel, runc or Docker could break out. Keep the host
  patched and dedicated.
- **Denial of service beyond the limits.** Resource limits, the preview cap and
  the disk guard bound the damage, but a determined PR author can still waste
  your CPU, memory, disk, or build time.
- Compromise of third parties: GitHub, Cloudflare, your DNS provider, container
  registries and base images.
- Secrets that you deliberately place in a preview's environment.

## Reporting problems

See [SECURITY.md](../SECURITY.md) for private vulnerability reporting.

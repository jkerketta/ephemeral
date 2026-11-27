# Security model

> **Draft for v0.1.0.** This page will be refined once the isolation work
> (per-preview networks, egress guard, build-time label check) has landed.
> Where a control is described as planned for v0.1.0, treat the release notes
> as authoritative.

Ephemeral builds and runs **code from pull requests** on your server. That is
the product. This page explains what that means for you, what Ephemeral does to
contain it, and what it does not.

## The short version

- Run Ephemeral on a **dedicated VM** that holds nothing you care about.
- The backend controls the Docker socket, which is effectively **root on the
  host**.
- PR code is contained by several layers, but you should still treat any
  preview as running untrusted code.
- Previews are **public** unless you turn on basic auth or Cloudflare Access.
- Linux x86_64 is the supported platform. macOS and Windows (Docker Desktop)
  are best effort and the network isolation guarantee does not apply there.

## Trust boundaries

| Party | Trusted? | Notes |
| --- | --- | --- |
| Operator (you) | Fully | Owns the host, `.env`, the GitHub App key and the Docker socket |
| Ephemeral backend | Trusted | Holds the Docker socket, the GitHub App private key and the database |
| PR author, same repo | Semi-trusted | Anyone who can push a branch can run code on your preview host |
| PR author, fork | Untrusted | Gated by the fork policy below |
| Visitors to a preview | Untrusted | Can reach whatever the preview serves |

## The Docker socket

The backend talks to Docker to build and run previews. Access to the Docker
socket is equivalent to root on the host: anyone who can drive it can mount the
host filesystem or start a privileged container. Consequently:

- Use a **dedicated VM or server**, not a laptop or a machine that hosts other
  workloads or credentials.
- Keep the backend's own attack surface small: it only listens behind Traefik
  and verifies every webhook signature. A blank `GITHUB_WEBHOOK_SECRET` fails
  closed.
- Anyone who compromises the backend owns the host. That is outside what
  Ephemeral can mitigate.

## What PR code can and cannot do

PR code runs inside containers built from the PR's Dockerfile or Compose file.
Ephemeral applies these controls on the server side, regardless of what the PR
asks for.

**Compose privilege filter.** Before `docker compose up`, the PR's Compose file
is checked. For repositories that are not on the operator's trusted allowlist,
these are rejected in any service:

- bind mounts (including the Docker socket) and file-backed secrets or configs;
- `include` and cross-file `extends`, and paths that climb out of the checkout;
- published `ports`;
- host namespaces (`network_mode: host`, `pid: host`, `ipc`/`uts: host`);
- added capabilities, devices, privileged mode and unconfined security options;
- external or named networks.

**Hardening of the web container.** The web service always runs with all
capabilities dropped and `no-new-privileges`, resource limits (CPU, memory and
process count), and a read-only root filesystem with tmpfs scratch space. The
opt-out label (`ephemeral.harden=false`) is ignored unless the operator
explicitly allowlists the repository.

**Per-preview networks (W2.1).** Each preview gets its own proxy network, so one
preview cannot connect to another preview, to the backend or to the database.
The shared proxy network is used only by Traefik, the backend and the tunnel
client.

**Egress guard (W2.2).** A small service installs firewall rules on the host so
preview containers, and image builds, cannot reach the local network
(10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16), link-local and cloud metadata
addresses (169.254.0.0/16, including 169.254.169.254), the host itself, or
other previews. Replies and the public internet are still allowed, so
`npm install` and API calls work. The guard is idempotent, survives restarts
and is removed by `ephemeral stop --purge`; `/health` reports its state.

**Fail-closed behavior (W2.3).** When ingress is anything other than `local`,
previews are **not built** unless the egress guard is active. An operator can
set `EPHEMERAL_ALLOW_UNGUARDED=true` to proceed without it. That logs a warning
and removes the network isolation guarantee, so only do it on a host that has
no sensitive neighbours.

**What PR code can still do.** It can use the CPU, memory and disk it is
allowed, make outbound requests to the public internet, serve any content on its
preview URL, and attack anything on that internet. It can read its own build
arguments and any environment variables you give the stack.

## Fork policy

Pull requests from forks are untrusted. The default policy is `label`:

- A fork PR builds only after someone adds the `ephemeral:preview` label.
- At build time (W2.4) Ephemeral looks up who applied the label and requires
  that person to have **write, maintain or admin** access. A label from a
  triage-level user does not trigger a build.
- Approval is by label, so it **persists across pushes**: new commits to an
  approved fork PR are built without a new approval. **Removing the label
  revokes** approval and stops future builds. Review forks that you label, and
  remove the label if the contents change in a way you did not intend.
- A PR whose head repository is missing or unknown is treated as a fork.

## Previews are public by default

A preview URL is reachable by anyone who knows or guesses it, on the public
internet if you use a tunnel or public DNS. Do not put real data in previews.
Turn on **basic auth** or **Cloudflare Access** (see
[INGRESS.md](./INGRESS.md)) to restrict access. Preview hostnames are not
secret.

## Platform support

Linux x86_64 (Ubuntu or Debian) is the supported platform and is tested before
each release. macOS and Windows through Docker Desktop are **best effort**, for
evaluation and development only: the egress guard cannot manage the Docker
Desktop VM's firewall, so the isolation guarantee does not apply. Do not run
untrusted fork PRs there.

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

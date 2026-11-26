# Security Policy

Ephemeral runs untrusted pull-request code on your server, so security reports
are taken seriously. Please read [`docs/SECURITY-MODEL.md`](./docs/SECURITY-MODEL.md)
first: it explains what Ephemeral does and does not protect against.

## Reporting a vulnerability

Report privately through GitHub:

1. Open the repository's **Security** tab.
2. Choose **Report a vulnerability** (private vulnerability reporting).
3. Describe the issue, the affected version, and steps to reproduce.

Direct link: <https://github.com/jkerketta/ephemeral/security/advisories/new>

**Please do not open a public issue or pull request for a suspected
vulnerability**, and do not discuss it publicly until a fix is released.

## What to expect

- Ephemeral is maintained on a best-effort basis. The target is to
  acknowledge a report within **7 days**; this is a goal, not a guarantee.
- Confirmed issues are fixed in a new release and published as a GitHub
  security advisory, with credit to the reporter if they wish.
- There is **no bug bounty**.

## Supported versions

Only the **latest release** receives security fixes. Please upgrade
(`ephemeral update`) before reporting, and confirm the issue still reproduces.

## Scope

In scope:

- the backend (webhook handling, job queue, GitHub client, API endpoints)
- the preview policy (compose privilege filter, fork/label policy)
- the generated compose override and per-preview networking
- the egress guard
- the installer and the `ephemeral` CLI

Out of scope (see the security model for the reasoning):

- a malicious operator, or anyone who already has access to the host or its
  Docker socket
- Linux kernel or container-runtime escapes
- denial of service beyond the documented resource limits
- previews being publicly reachable when no access control was configured
- macOS or Windows (Docker Desktop) hosts, which are best effort and do not
  provide the network isolation guarantee
- vulnerabilities in third-party software (Docker, Traefik, Cloudflare,
  PostgreSQL); report those upstream

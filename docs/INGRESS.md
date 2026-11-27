# Ingress: how reviewers reach previews

Every preview gets a hostname of the form
`pr-<n>-<owner>-<repo>-<hash6>.<TRAEFIK_DOMAIN>` (owner and repo lowercased,
at most 20 characters each; the hash keeps repos with similar names apart),
for example `pr-42-acme-shop-1a2b3c.preview.example.com`. GitHub also needs one public
**webhook host** (`EPHEMERAL_TUNNEL_HOST`) that reaches the backend. Both
go through Traefik. `EPHEMERAL_INGRESS` decides how the outside world
reaches Traefik, and whether the preview links Ephemeral posts are `http`
or `https`.

| Mode | Use when | Preview URL | Needs |
|---|---|---|---|
| `local` | dev, a single machine or a LAN | `http://…` | nothing (or any tunnel for webhooks) |
| `cloudflare-tunnel` | **recommended**: behind NAT, no open ports | `https://…` (TLS at Cloudflare) | a domain on Cloudflare plus a tunnel token |
| `acme` | a public server with ports 80 and 443 open | `https://…` (Let's Encrypt) | DNS records pointing at the host, plus `ACME_EMAIL` |

Run `./installer/install.sh` to set the mode, domain, webhook host and
token/email interactively (or with `--ci` and environment variables). Then
start with `ephemeral start`. The CLI refuses to start a mode that is
missing its token or email.

Traefik's static configuration lives in the `traefik` service's `command:`
in `docker-compose.yml`. It defines the entrypoints `web` (:80) and
`websecure` (:443), and an ACME resolver named `le` that only acme-mode
routers use.

Traefik reaches each preview on that preview's own network: the backend
connects the `traefik` container to it after the stack starts and
disconnects it before teardown. With `cloudflare-tunnel` or `acme`, previews
are only built while the egress guard is healthy
([`SECURITY-MODEL.md`](./SECURITY-MODEL.md#fail-closed-builds)); `local`
builds without it and logs a warning.

---

## `cloudflare-tunnel` (recommended)

cloudflared runs as a container (compose profile `cloudflare`, started for
you by `ephemeral start`). It dials out to Cloudflare, so no inbound ports
are needed. Cloudflare terminates TLS and forwards plain HTTP to
`http://traefik:80` on the `ephemeral-proxy` network.

Example names below: zone `example.com`, previews under
`*.preview.example.com`, webhook host `ephemeral.example.com`.

1. **Create a tunnel.** Cloudflare dashboard → **Zero Trust → Networks →
   Tunnels → Create a tunnel → Cloudflared**. Name it (e.g. `ephemeral`).
   On the "install connector" step, copy the **token** (the long string
   after `--token`). Don't run the install command: the compose service
   runs the connector.
2. **Add public hostnames** to the tunnel (tab **Public Hostname**, or
   "Published application routes" in newer dashboards):

   | Subdomain | Domain | Service |
   |---|---|---|
   | `*.preview` | `example.com` | `HTTP` → `traefik:80` |
   | `ephemeral` | `example.com` | `HTTP` → `traefik:80` |

3. **DNS.** Cloudflare creates the CNAME for the plain hostname
   automatically. For the wildcard, check **DNS → Records** and, if it is
   missing, add **CNAME** `*.preview` → `<tunnel-id>.cfargotunnel.com`
   (proxied, orange cloud). The tunnel ID is on the tunnel's overview page.
4. **TLS certificate coverage.** Cloudflare's free Universal SSL covers
   `example.com` and `*.example.com` only, not second-level names such as
   `pr-1-x.preview.example.com`. Either:
   - set `TRAEFIK_DOMAIN=example.com`, so previews sit at
     `pr-1-x.example.com` (use a dedicated zone if you don't want previews
     next to production names), or
   - keep `preview.example.com` and enable **Total TLS** or an **Advanced
     Certificate** for `*.preview.example.com`.
5. **Configure Ephemeral** (the installer asks for each value):

   ```dotenv
   EPHEMERAL_INGRESS=cloudflare-tunnel
   CLOUDFLARE_TUNNEL_TOKEN=<token from step 1>
   TRAEFIK_DOMAIN=preview.example.com
   EPHEMERAL_TUNNEL_HOST=ephemeral.example.com
   ```

6. `ephemeral start`, then set the GitHub App webhook URL to
   `https://ephemeral.example.com/webhook` ([`GITHUB-APP.md`](./GITHUB-APP.md)).
   Check with `ephemeral logs cloudflared`: it should report "Registered
   tunnel connection" four times.

### Restrict previews with Cloudflare Access (optional, recommended)

Previews of private repos should not be public. In **Zero Trust → Access →
Applications → Add an application → Self-hosted**:

- Application domain: `*.preview.example.com`.
- Policy: **Allow** for your team, e.g. *Emails ending in* `@example.com`,
  or *GitHub organization* after adding GitHub as a login method under
  **Settings → Authentication**.
- **Do not** put the webhook host (`ephemeral.example.com`) behind Access.
  GitHub cannot log in, so deliveries would fail. If you must protect it,
  add a **Bypass** policy for the path `/webhook`. The HMAC signature
  already authenticates deliveries.

As an alternative, or in addition, use basic auth (next section).

---

## `acme` (public host, Let's Encrypt)

Traefik terminates TLS itself on `websecure` (:443). It gets one
certificate per hostname through the HTTP-01 challenge on `web` (:80),
and stores them in the `letsencrypt` volume.

1. **DNS:** point records at the host's public IP:
   - `A ephemeral.example.com → <ip>` (webhook host)
   - `A *.preview.example.com → <ip>` (wildcard for previews; a plain
     `A` record is fine because no CNAME is needed)
2. **Firewall:** allow inbound TCP **80** (challenges and plain-HTTP
   webhooks) and **443**.
3. **Configure Ephemeral:**

   ```dotenv
   EPHEMERAL_INGRESS=acme
   ACME_EMAIL=ops@example.com
   TRAEFIK_CERTRESOLVER=le        # the installer sets this for acme
   TRAEFIK_DOMAIN=preview.example.com
   EPHEMERAL_TUNNEL_HOST=ephemeral.example.com
   ```

4. `ephemeral start`. The first request to each new preview hostname waits a
   few seconds while its certificate is issued. Check with
   `ephemeral logs traefik`.

**Previews calling public URLs on this host.** A preview that requests its
own (or another preview's) `https://` URL connects to this host's public IP.
With Docker's default userland proxy that connection reaches the host itself,
which the egress guard drops. Set `EPHEMERAL_GUARD_ALLOW_HOST_TCP_PORTS="80 443"`
in `.env` to allow it ([`CONFIGURATION.md`](./CONFIGURATION.md#egress-guard)).

**Rate limits.** Let's Encrypt allows about 50 certificates per registered
domain per week, and 5 duplicate certificates per week. Every new preview
hostname costs one. Busy repos should use a wildcard via DNS-01 instead.
While testing, you can point at the staging CA (see below).

### Advanced: wildcard certificate via DNS-01

HTTP-01 cannot issue wildcards. With DNS-01, Traefik gets
`*.preview.example.com` once and reuses it for every preview. Traefik takes
its static configuration from one source only, so restate the full
`command:` list from `docker-compose.yml` in a `docker-compose.override.yml`
next to it, swap the challenge, and add the provider's credentials. The
`ephemeral` CLI loads the override automatically.

```yaml
# docker-compose.override.yml (example for Cloudflare DNS)
services:
  traefik:
    environment:
      - CF_DNS_API_TOKEN=${CF_DNS_API_TOKEN}   # Zone:DNS:Edit token
    command:
      # ...every flag from docker-compose.yml, except
      #    --certificatesresolvers.le.acme.httpchallenge.entrypoint=web, plus:
      - "--certificatesresolvers.le.acme.dnschallenge.provider=cloudflare"
      - "--entrypoints.websecure.http.tls.certresolver=le"
      - "--entrypoints.websecure.http.tls.domains[0].main=preview.example.com"
      - "--entrypoints.websecure.http.tls.domains[0].sans=*.preview.example.com"
      # optional while testing:
      # - "--certificatesresolvers.le.acme.caserver=https://acme-staging-v02.api.letsencrypt.org/directory"
      # optional: send plain-HTTP visitors to HTTPS
      # - "--entrypoints.web.http.redirections.entrypoint.to=websecure"
```

Provider names and their variables are listed in Traefik's ACME docs
("dnsChallenge providers").

---

## `local`

Everything stays on plain HTTP on port 80. Preview links are
`http://pr-<n>-<owner>-<repo>-<hash6>.<TRAEFIK_DOMAIN>`, and they only work
where that name resolves to this machine.

- **Zero-setup DNS:** `TRAEFIK_DOMAIN=127.0.0.1.sslip.io` (this machine)
  or `<lan-ip>.sslip.io` (your LAN). sslip.io resolves any
  `*.<ip>.sslip.io` name to that IP.
- **Webhooks:** GitHub still needs a public URL. Run any tunnel to port 80,
  for example `cloudflared tunnel --url http://localhost:80` or
  `ngrok http 80`, and set `EPHEMERAL_TUNNEL_HOST` to its hostname. The
  tunnel only carries webhooks. Reviewers elsewhere can't open the
  previews, so use `cloudflare-tunnel` for that.

---

## Preview access control

Previews run PR code and may show private data. With `cloudflare-tunnel` or
`acme`, they are reachable by anyone who learns the hostname, and hostnames
are predictable. The backend logs this warning once, at the first webhook,
when that is the case:

> previews are publicly reachable; set EPHEMERAL_PREVIEW_BASIC_AUTH or
> protect *.domain with Cloudflare Access

Your options:

- **Cloudflare Access** (tunnel mode): see above. This is the best fit: SSO,
  no shared password.
- **Basic auth** (any mode): every preview router gets a Traefik
  `basicauth` middleware.

  ```bash
  htpasswd -nbB reviewer 'a-long-password'   # from apache2-utils / httpd-tools
  # reviewer:$2y$05$...
  ```

  Paste the output into `.env` **in single quotes**:
  `EPHEMERAL_PREVIEW_BASIC_AUTH='reviewer:$2y$05$...'`. The single quotes
  stop docker compose from expanding the `$…` parts as variables. Do
  **not** double the `$` signs, because Ephemeral escapes them when it
  writes the preview labels. Separate several users with commas. Run
  `ephemeral start` to apply it: the backend is recreated, and each preview
  picks it up on its next build (push, or `ephemeral rebuild OWNER/REPO N`).

---

## Webhook host rules

`EPHEMERAL_TUNNEL_HOST` is placed inside a Traefik rule
(``Host(`…`)``), so it must be a bare hostname: no scheme, path, spaces or
backticks. A backtick breaks the rule, and Traefik silently drops the
backend router, after which every delivery 404s. The installer rejects such
values and `ephemeral start` refuses to run with one. The backend is routed
on both `web` and `websecure`, so the webhook works over plain HTTP (behind
a tunnel) and over HTTPS (acme).

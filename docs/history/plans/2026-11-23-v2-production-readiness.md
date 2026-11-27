# Ephemeral V2 — Production Readiness Plan & Spec

> Supersedes the remaining open items of the Phase 3/4 plans. Every finding ID
> (S*, R*, O*) refers to [`docs/history/STATUS-2026-11-23.md`](../STATUS-2026-11-23.md).
> Steps use checkbox syntax for tracking; each task lands as its own PR with
> regression tests (coverage gate stays ≥ 95 %).

**Goal:** a reviewer on any machine opens a PR on a private repo and gets a
working, TLS-protected, auto-updating, auto-cleaned preview. PR content must not
be able to touch backend secrets, the Docker socket, the state DB, or other
tenants.

**Architecture after V2:**

- Every preview is a Compose project. Single-Dockerfile repos get a
  synthesized compose file.
- The backend never recreates containers. It adds a generated **override
  file** that injects routing, hardening, limits and networks.
- Policy is validated on Compose's **normalized model**
  (`docker compose config --format json`) with an **allowlist**, not on raw
  YAML.
- Webhooks only enqueue durable jobs. One worker processes them, coalescing
  per PR.
- Docker labels are the source of truth for reconciliation.
- Notifications are best-effort side effects and never roll back provisioning.

**Out of scope for V2:** multi-host scheduling, Kubernetes, non-GitHub forges.

---

## 0. Decisions needed from you (block Phase B)

| # | Question | Options | Recommendation |
|---|---|---|---|
| Q1 | How do reviewers reach previews? | (a) **Cloudflare Tunnel** with wildcard hostname · (b) public host + Traefik ACME (DNS-01 wildcard) · (c) local only | **(a)** — works behind NAT, TLS for free, and replaces ngrok with a *stable* webhook hostname |
| Q2 | Fork PRs | deny · build only after a maintainer adds label `ephemeral:preview` · always | **label** |
| Q3 | Preview access control | none · basic-auth · GitHub-org OAuth (oauth2-proxy forwardAuth) · Cloudflare Access | **Cloudflare Access** if Q1=(a), otherwise basic-auth in B and OAuth in D |
| Q4 | Rebuild semantics | in-place `up --build` (brief swap downtime) · blue/green | **in-place** in V2, blue/green later |
| Q5 | Dashboard in V2? | CLI only · read-only web page | **CLI only** (D5 later) |

---

## 1. Specs (contracts the tasks implement)

### 1.1 Naming (fixes S4, R13)

```text
slug(x)    = lowercase(x), [^a-z0-9-]→'-', collapse '-+', strip '-'
hash6      = sha1(lowercase(owner/repo)).hex[:6]
scope      = f"{slug(owner)[:20]}-{slug(repo)[:20]}-{hash6}"   # injective via hash, ≤ 48 chars
host_label = f"pr-{n}-{scope}"            # assert len ≤ 63, else shorten repo part
hostname   = f"{host_label}.{PREVIEW_DOMAIN}"
project    = f"ephemeral-pr-{n}-{scope}"  # lowercase, Compose-valid; prefix kept for sweeps/scripts
router     = f"preview-{n}-{scope}"
```

### 1.2 Labels contract (on every container, network and volume Ephemeral creates)

| Label | Value |
|---|---|
| `ephemeral.managed` | `true` |
| `ephemeral.repo` | `owner/repo` (lowercased) |
| `ephemeral.pr` | `<n>` |
| `ephemeral.sha` | head SHA being served |
| `ephemeral.preview_id` | DB row UUID |
| `ephemeral.preview` | `true` (web service only; kept for the CLI count) |

The backend **refuses** to stop or remove anything that lacks
`ephemeral.managed=true` plus a matching `ephemeral.repo`/`ephemeral.pr`. This
closes the S3 tamper path even if the DB is compromised.

### 1.3 Data model (Alembic migration `0001_v2`)

`previews`:

- Identity and source: `id uuid pk`; `repository text`; `pr_number int`, with
  **UNIQUE (repository, pr_number)**; `head_ref text`; `head_sha char(40)`;
  `served_sha char(40) null`; `is_fork bool`.
- Lifecycle: `state enum(queued, building, ready, failed, destroying,
  destroyed)`; `project text`; `url text`; `failure_reason text null`;
  `log_tail text null` (≤ 8 KB, sanitized).
- GitHub links: `comment_id bigint null`; `deployment_id bigint null`;
  `installation_id bigint`.
- Timestamps: `created_at`, `updated_at`, `last_push_at`, `ready_at null`.

`jobs`:

- Fields: `id`; `preview_key (repository, pr_number)`; `kind enum(upsert,
  destroy)`; `sha`; `delivery_id`; `status enum(pending, running, done,
  dead)`; `attempts int`; `run_after timestamptz`; `created_at`.
- Indexes: `(status, run_after)`.

`deliveries`: `delivery_id pk`, `received_at`. This is durable replay
protection with a 24 h TTL, pruned by the reconciler.

### 1.4 Event → action matrix

| Event / action | Condition | Job |
|---|---|---|
| `pull_request.opened`, `.reopened`, `.synchronize`, `.ready_for_review` | policy allows (1.6) | `upsert(sha=head.sha)` |
| `pull_request.labeled` with `ephemeral:preview` | fork PR, labeler is a maintainer | `upsert` |
| `pull_request.unlabeled` `ephemeral:preview` | fork PR | `destroy` |
| `pull_request.closed` | — | `destroy` |
| `pull_request.converted_to_draft` | `SKIP_DRAFTS=true` | `destroy` |
| `installation.deleted` / `.suspend` | — | `destroy` all previews of that installation |
| `installation_repositories.removed` | — | `destroy` previews of the removed repos |
| anything else | — | 200 ignored |

**Coalescing:** before running an `upsert`, the worker drops older pending
upserts for the same key. If `job.sha != PR head` (one GET
`/repos/{o}/{r}/pulls/{n}`), the job is skipped as superseded. A `destroy`
cancels pending upserts for its key.

### 1.5 Pipeline (`upsert` job); every step has a timeout and a state transition

1. `state=building`. Update the sticky comment to "Building `sha7`…". Set
   commit status `pending`. Create a deployment (environment
   `preview/pr-{n}`) with status `in_progress`.
2. **Fetch** (fixes R2, R3, R4; 120 s timeout):

   ```text
   git init
   git -c http.extraHeader="Authorization: basic <b64 x-access-token:TOKEN>" \
       fetch --depth=1 https://github.com/{base}.git +refs/pull/{n}/head:pr
   ```

   Then verify that `rev-parse pr == head.sha`; otherwise mark the job
   superseded. Pass the token through the `GIT_CONFIG_COUNT/KEY/VALUE` env, so
   it never appears in argv or `.git/config`. Run with a minimal env and
   `GIT_TERMINAL_PROMPT=0`.
3. **Resolve compose:** use the repo's compose file. If there is none but a
   `Dockerfile` exists, synthesize:

   ```yaml
   services:
     web:
       build: .
       labels: {ephemeral.web: "true"}
       environment: {PORT: "${DEFAULT_PORT}"}
   ```

   If neither exists, fail with the reason "no compose file or Dockerfile".
4. **Normalize + policy** (1.7; fixes S2): run
   `docker compose -p P -f user.yml config --format json` (minimal env) and
   apply the allowlist validator to the JSON. Any violation fails the job with
   the human-readable list.
5. **Write the override** (1.8), then **build** (900 s timeout):
   `docker compose -p P -f user.yml -f override.yml build`. A build failure
   leaves the previous containers serving (fixes R9).
6. **Up + readiness** (180 s timeout; fixes R11):
   `docker compose -p P -f … up -d --remove-orphans --wait --wait-timeout 180`.
   Then an HTTP probe through Traefik: `GET http://traefik/ Host: <hostname>`;
   any status < 500 counts as ready.
7. Mark the row `state=ready`, set `served_sha`, **commit**. Only then notify
   (fixes R5): sticky comment "Ready", deployment status `success` with
   `environment_url`, commit status `success`. Each notification gets 3 retries
   with backoff; a failure is logged and never unwinds provisioning.
8. **On failure:** `state=failed`, store `failure_reason` and the sanitized
   last 50 lines of build/up output. The comment shows them in `<details>`;
   statuses and deployment become `failure`. If nothing was serving before,
   run `compose down -v` for the half-up project.

**Destroy job:**

```text
docker compose -p P down -v --rmi local --remove-orphans
```

Then a label sweep for leftovers (1.2). Set `state=destroyed`; the comment
becomes "Preview removed", the deployment `inactive`. The row is kept 7 days
for history, then the reconciler deletes it.

### 1.6 Trust policy (fixes S6)

| Setting | Default | Meaning |
|---|---|---|
| `EPHEMERAL_ALLOWED_OWNERS` | *(empty = any installation)* | comma list of orgs/users; others get ignored with a log line |
| `EPHEMERAL_ALLOWED_REPOS` | empty | optional exact `owner/repo` list (wins over owners) |
| `EPHEMERAL_FORK_PRS` | `label` | `deny` \| `label` \| `allow` |
| `EPHEMERAL_FORK_LABEL` | `ephemeral:preview` | label that authorizes a fork build; labeler `author_association ∈ {OWNER, MEMBER, COLLABORATOR}` |
| `EPHEMERAL_SKIP_DRAFTS` | `true` | no previews for draft PRs |

The docs must say to keep the GitHub App **private** ("Only on this account").

### 1.7 Compose policy: allowlist on the normalized model (fixes S2, S3)

The validator walks `config --format json` output. Anything not explicitly
allowed is a violation (unless the repo is in `EPHEMERAL_COMPOSE_TRUSTED_REPOS`).

**Top level:**

- **Allowed:** `name`, `services`, `volumes` (non-external, default driver,
  no `driver_opts`), `networks` (non-external, default bridge driver, no
  `driver_opts`, no `ipam` with a host subnet), `x-*`.
- **Rejected:** `secrets`, `configs`, external networks or volumes, `include`
  (already resolved by `config`, so it's harmless at this point).

**Per-service allowed keys:**

- Image and build: `image`, `build` (see below).
- Process: `command`, `entrypoint`, `working_dir`, `user`, `environment`,
  `env_file` (path must resolve inside the checkout), `labels`, `healthcheck`,
  `depends_on`, `restart`, `stop_signal`, `stop_grace_period`, `init`,
  `tmpfs`, `shm_size` (≤ 256m).
- Networking: `expose`, `hostname`, `networks` (project-local only, with
  `aliases`), `extra_hosts` (no `host-gateway`).
- Storage: `volumes` — only `type: volume` with a project-local name, or
  `type: tmpfs`. **All binds are rejected**, including relative ones: the
  daemon resolves them on the host, not in the checkout.
- Hardening, accepted as given and then forced by the override: `read_only`,
  `cap_drop`, `security_opt` with `no-new-privileges` only.
- `deploy.resources.limits` is capped by the server maximums.

**`build` allowed:** `context` and `dockerfile` inside the checkout, `args`,
`target`, `labels`, `cache_from` (registry refs only). **Rejected:**
`additional_contexts` outside the checkout, `network`, `privileged`,
`entitlements`, `secrets`, `ssh`, `extra_hosts`.

**Always rejected:** `privileged`, `pid` (non-private), `ipc`, `uts`,
`userns_mode`, `cgroup`, `cgroup_parent`, `network_mode` (other than
`service:<same-project service>`), `devices`, `device_cgroup_rules`, `gpus`,
`cap_add`, `sysctls`, `volumes_from`, `runtime`, `isolation`, `oom_kill_disable`,
`oom_score_adj` < 0, `security_opt` unconfined, `ports` (host publishing),
`links` to external containers, `external_links`, `mac_address`, `ipv4_address`.

The minimal subprocess env (fixes **S1**) is mandatory for *every* compose and
git call:

```text
PATH, HOME=/tmp/eph-home, DOCKER_HOST, DOCKER_BUILDKIT=1, COMPOSE_BAKE=false
```

Server-side per-repo env (D2) is passed through an explicit `--env-file` that
the backend writes, never inherited from the process.

### 1.8 Override file template (replaces the `attach_traefik` recreate, fixes S5, R12)

```yaml
# generated: never edit; one per (repo, pr)
services:
  <each service>:
    labels: {ephemeral.managed: "true", ephemeral.repo: "<r>", ephemeral.pr: "<n>",
             ephemeral.sha: "<sha>", ephemeral.preview_id: "<id>"}
    mem_limit: ${EPHEMERAL_PREVIEW_MEMORY:-512m}
    cpus: ${EPHEMERAL_PREVIEW_CPUS:-0.5}
    pids_limit: ${EPHEMERAL_PREVIEW_PIDS:-256}
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    ports: !reset []                      # Compose ≥ 2.24
    restart: unless-stopped
  <web service>:
    labels:
      ephemeral.preview: "true"
      traefik.enable: "true"
      traefik.docker.network: ephemeral-proxy
      traefik.http.routers.<router>.rule: Host(`<hostname>`)
      traefik.http.routers.<router>.entrypoints: <web|websecure>
      traefik.http.routers.<router>.tls: "<true when ingress=acme>"
      traefik.http.routers.<router>.middlewares: <auth middleware if Q3>
      traefik.http.services.<router>.loadbalancer.server.port: "<port>"
    networks: [default, ephemeral-proxy]
    read_only: true                       # unless repo ∈ HARDEN_OPTOUT_REPOS
    tmpfs: ["/tmp:size=64m"]
networks:
  ephemeral-proxy: {external: true, name: ephemeral-proxy}
```

The web port is resolved in this order: `ephemeral.port` label → lowest
`expose` → image `EXPOSE` (inspect after build) → `DEFAULT_PORT`.

### 1.9 Ingress (fixes R1, O1)

| `EPHEMERAL_INGRESS` | Stack changes | URL |
|---|---|---|
| `local` | as today; remove the :8080 publish | `http://<hostname>` |
| `cloudflare-tunnel` | add a `cloudflared` service (token from `.env`) on `ephemeral-proxy`; tunnel ingress `*.PREVIEW_DOMAIN → http://traefik:80` and `WEBHOOK_HOST → http://traefik:80`; Cloudflare DNS `*.PREVIEW_DOMAIN` CNAME to the tunnel | `https://<hostname>` |
| `acme` | Traefik `websecure :443` + `certificatesResolvers.le` (DNS-01 wildcard via provider env, or HTTP-01); redirect `web → websecure` | `https://<hostname>` |

`PREVIEW_URL_SCHEME` is derived, never hardcoded. Make Traefik's `platform:`
overridable (O1); pin the image by digest.

### 1.10 Network topology (fixes S3, S8)

```yaml
networks:
  ephemeral-proxy:   {name: ephemeral-proxy}                   # Traefik + web services (+ cloudflared)
  ephemeral-control: {name: ephemeral-control, internal: true}  # backend + db only
```

- `CONTROL_NETWORK_NAME` must equal the literal name. The contract test
  asserts the explicit `name:` (replacing today's "unnamed" assertion).
- The installer generates `POSTGRES_PASSWORD` (`openssl rand -hex 24`).
  `DATABASE_URL` is assembled in compose.
- Phase D4 option: one network per preview, with Traefik connected on create
  and disconnected on destroy, so previews can't reach each other.

### 1.11 PR feedback (fixes R10)

There is exactly one bot comment per PR, found by the marker
`<!-- ephemeral:preview:v1 -->` (looked up via `comment_id`, with a fallback
search) and **edited in place**:

```markdown
<!-- ephemeral:preview:v1 -->
### 🟡 Preview building · `abc1234`
…
### ✅ Preview ready · `abc1234` · built in 2m14s
🔗 https://pr-12-acme-web-3f2a1c.preview.example.com
<sub>Updates on every push · removed when the PR closes</sub>
…
### ❌ Preview failed · `abc1234`
**Reason:** compose policy rejected `services.db.ports` (host port publishing is not allowed)
<details><summary>Last 50 log lines</summary>

```text
…sanitized…
```

</details>
Last good preview still live: https://…  (`9f8e7d6`)
…
### 🗑️ Preview removed
```

Statuses: context `ephemeral/preview`, `pending` → `success` | `failure`. The
deployment uses environment `preview/pr-{n}`, with `transient_environment:
true`.

### 1.12 GitHub App manifest (document in `docs/GITHUB-APP.md`, automate in C5)

- **Permissions:** Metadata read · Contents **read** · Pull requests **read &
  write** · Commit statuses **write** · Deployments **write**.
- **Events:** Pull request. `installation` and `installation_repositories` are
  delivered automatically.
- **Visibility:** private ("Only on this account").

### 1.13 Config additions (all documented in `.env.example`)

`PREVIEW_DOMAIN` (renamed from `TRAEFIK_DOMAIN`; keep an alias) ·
`EPHEMERAL_INGRESS` · `CLOUDFLARE_TUNNEL_TOKEN` · `ACME_EMAIL` /
`ACME_DNS_PROVIDER` · `EPHEMERAL_WEBHOOK_HOST` (replaces
`EPHEMERAL_TUNNEL_HOST`; validate: no backticks or spaces, else refuse to
start) · trust policy (1.6) · `EPHEMERAL_PREVIEW_MEMORY/CPUS/PIDS` ·
`EPHEMERAL_MAX_PREVIEWS` (default 10) · `EPHEMERAL_MAX_CONCURRENT_BUILDS`
(default 2) · `EPHEMERAL_PREVIEW_TTL_HOURS` (default 168, idle since last
push) · `EPHEMERAL_MIN_FREE_GB` (default 10) · `EPHEMERAL_IMAGE_RETENTION_DAYS`
(default 3) · `LOG_LEVEL` / `LOG_FORMAT=text|json` · `POSTGRES_PASSWORD`.

---

## 2. Phases

### Phase A — Stop the bleeding (security + correctness hotfixes), ≈ 2 days

Small PRs, no architecture change; each ships with a regression test (most of
them are the 2026-11-23 probe tests inverted).

- [ ] **A0 Host hygiene.** Free host disk. Then remove the 2026-11-23 harness
  leftovers:

  ```text
  docker compose -p ephemeral-e2e down -v --rmi all
  docker compose -p ephemeral-pr-901-jkerkettaephemeral-test-app down -v --rmi all
  docker builder prune
  ```

  The last command removes the whole build cache, so confirm first. Add a
  disk-space precheck to `smoke-check.sh`.
- [ ] **A1 (S1)** Minimal env for every `subprocess`/GitPython call. Test: the
  backend env holds a sentinel and the compose subprocess env must not.
- [ ] **A2 (S3, S8)** Explicit `name: ephemeral-control`, `internal: true`;
  generated DB password; reject `networks.*.external` and any network named
  `ephemeral-*` in PR compose; label-checked stop/remove (1.2). Update
  `test_network_topology.py`.
- [ ] **A3 (S2, interim)** Until the full allowlist lands in B2, extend the
  denylist to `include`/`extends.file`, string-typed values in boolean/mode
  keys (refuse `${…}` there), relative binds, top-level `secrets`/`configs`,
  `build.context`/`additional_contexts` outside the checkout, `env_file`
  outside the checkout, `ports`, `ipc`, `uts`, `security_opt` unconfined,
  `sysctls`, `volumes_from`. A probe test for each.
- [ ] **A4 (S4, R13)** New naming (1.1) everywhere, plus a one-shot migration
  that renames nothing but computes new names for new previews; old ones get
  destroyed on next event.
- [ ] **A5 (R6, R7)** `logging.config.dictConfig` in `main.py` (respects
  `LOG_LEVEL`). Fix the sweep with ISO parsing, and add a test using the real
  docker-py attr shape. Remove the image on single-image teardown; use
  `down -v --rmi local --remove-orphans` for stacks.
- [ ] **A6 (R5, R14, R16)** Persist the record and `db.commit()` **before**
  notifications; wrap notifications best-effort; label-based teardown fallback
  when no row exists. Persist `failed` (create the row on first attempt,
  `state=building`). Add UNIQUE `(repository, pr_number)`. Fix the NameError
  import.
- [ ] **A7 (R8)** Handle `reopened`; teardown on `installation.deleted` and
  `installation_repositories.removed`.
- [ ] **A8 (O1)** Drop the `8080:8080` publish (or serve the dashboard only
  behind auth on `traefik.<domain>`); make the Traefik platform overridable via
  `TRAEFIK_PLATFORM`.

*Phase A done when:* all inverted probes pass, the coverage gate holds, and
`smoke-check.sh` passes on the host.

### Phase B — Real end to end for reviewers, ≈ 1 week (needs Q1–Q4)

- [ ] **B1 (R2, R3, R4)** Authenticated `refs/pull/{n}/head` fetch with SHA
  verification and the superseded skip (1.5 step 2). App permission Contents:
  read. Tests use a local bare repo served over `file://` with a
  `refs/pull/1/head` ref, plus a token-never-in-argv assertion.
- [ ] **B2 (S2, S5, R9, R11, R12, R15)** Unified compose pipeline:
  synthesized compose for Dockerfile repos, normalized-model allowlist (1.7),
  override file (1.8), `build` → `up --wait` → HTTP probe. **Delete**
  `attach_traefik`, `_build_image_*`, `_start_container_sync` (≈ 400 lines)
  and their tests; port the still-valid assertions. Add the digest-pinned
  `docker-buildx` plugin to the backend image so BuildKit features work.
- [ ] **B3 (R1)** Ingress modes (1.9). The installer asks for the mode, domain
  and token; derive `PREVIEW_URL_SCHEME`. Docs: `docs/INGRESS.md` with the
  Cloudflare walkthrough.
- [ ] **B4 (R10)** Sticky comment, deployments, statuses (1.11). Store
  `comment_id`/`deployment_id`. Sanitized log tail (reuse
  `_sanitize_process_output`; also scrub anything matching the token).
- [ ] **B5 (S6)** Trust policy (1.6), including `labeled`/`unlabeled` and
  draft handling.
- [ ] **B6 (S7)** Preview access control per Q3 (Traefik middleware label in
  the override).
- [ ] **B7** `docs/GITHUB-APP.md` (1.12) and README rewrite of the setup path.

*Phase B done when* the live checklist (§3.4) passes from a second machine on a
**private** repo, plus one fork PR under `label` policy.

### Phase C — Durability and operations, ≈ 1 week

- [ ] **C1 (R17)** `jobs` + `deliveries` tables. The webhook inserts and
  returns 202. A single worker task pulls with `FOR UPDATE SKIP LOCKED`,
  coalesces (1.4), and retries with backoff (max 3, then `dead`). In-memory
  locks and the replay LRU go away.
- [ ] **C2** Reconciler, at startup and every 5 min:
  - **Labels vs rows.** Containers labeled `ephemeral.managed` with no live
    row → destroy. A `ready` row whose containers are gone → enqueue an upsert.
  - **Stuck state.** A row stuck in `building` with no running job (crash) →
    `failed`.
  - **Garbage collection.** Prune images older than
    `EPHEMERAL_IMAGE_RETENTION_DAYS`, run
    `docker builder prune --keep-storage 10GB`, delete `destroyed` rows older
    than 7 d and `deliveries` older than 24 h.
- [ ] **C3** Caps and TTL:
  - `MAX_PREVIEWS`: refuse with a comment "queue full".
  - `MAX_CONCURRENT_BUILDS`.
  - TTL destroy, with a comment saying a push recreates the preview.
  - **Disk guard:** refuse builds when free space is below `MIN_FREE_GB`. It
    would have prevented today's host outage.
- [ ] **C4 (O6)** Alembic (baseline = current schema + `0001_v2`); `/ready`
  (DB + Docker ping) vs `/health` (liveness); `/metrics` (Prometheus):
  `ephemeral_builds_total{result}`, `ephemeral_build_seconds`,
  `ephemeral_active_previews`, `ephemeral_jobs_pending`.
- [ ] **C5 (O4, O5)**
  - CLI: `ephemeral update` (pull + build + restart), `previews` (table from
    the API or DB), `destroy <owner/repo> <n>`, `doctor` (= smoke-check),
    `logs --preview <owner/repo> <n>`.
  - Installer: `ephemeral init` GitHub App manifest flow, which opens the
    browser, receives the code on a localhost callback, and writes the
    key/secret/id. It also generates the DB password and webhook secret.
- [ ] **C6 (O3)** GitHub Actions:
  - Checks: `pytest --cov` (95 % gate), `ruff`, `mypy --strict` on
    `app/services`, `shellcheck`, `docker compose config -q`, backend image
    build.
  - **e2e job:** on an ubuntu runner, the committed version of the
    2026-11-23 harness (`scripts/e2e-local.sh`: mock GitHub + real Docker +
    the testapp) runs open → ready → push → fail-keeps-old → close → zero
    leftovers.

### Phase D — Polish (optional)

- D1 Blue/green rebuilds (Q4), with zero downtime on push.
- D2 Server-side per-repo secrets (`/etc/ephemeral/repos/<owner>__<repo>.env`
  → `--env-file`), never applied to fork PRs.
- D3 `.ephemeral.yml` read from the **base** branch: service name, port,
  healthcheck path, build args. PR-head config may only change
  non-privileged fields.
- D4 Per-preview networks; egress block for `169.254.169.254` and RFC1918
  (an iptables `DOCKER-USER` rule, documented).
- D5 Read-only web dashboard behind GitHub OAuth (list, logs, rebuild,
  destroy).
- D6 Threat model doc + `SECURITY.md` + `LICENSE` (pre-publication checklist §2).

---

## 3. Test plan

### 3.1 Unit and contract

- Keep the 95 % gate.
- Every finding gets a regression test, named `test_<finding-id>_…`.
- The policy validator gets a table-driven test file. Each case is a fixture
  compose plus the expected violation path. There's one case per §1.7 rule
  plus the 2026-11-23 bypasses: include, extends, interpolation, relative
  traversal, `secrets.file=/var/run/docker.sock`, `build.context=/app`,
  `env_file=/proc/1/environ`, `${GITHUB_WEBHOOK_SECRET}`.

### 3.2 Probe inversion

The 13 probes (P1–P15) from 2026-11-23 become assertions of the fixed
behavior.

### 3.3 Local e2e harness (CI and dev), `scripts/e2e-local.sh`

- **Setup:** isolated compose project (`ephemeral-e2e`, Traefik :8081),
  `scripts/mock-github.py` (records requests, serves
  installation/token/status/comment/deployment endpoints), a throwaway key,
  and a local bare git remote (`GITHUB_GIT_BASE_URL` override for tests) so
  private/fork fetch is exercised without real GitHub.
- **Scenarios:**
  1. open → ready (HTTP 200 through Traefik with the Host header).
  2. push → same URL, new `ephemeral.sha`.
  3. push with a broken Dockerfile → old SHA still served, failure comment
     with the log tail.
  4. policy-violating compose → rejected and nothing started.
  5. close → zero containers, volumes, images or networks with label
     `ephemeral.managed`.
  6. kill the backend mid-build → the reconciler cleans up on restart.
- **Disk guard:** check free space before starting; abort below 15 GB.

### 3.4 Live checklist (operator, once per release; replaces runbook §2–3)

From a machine that isn't the host:

1. Private repo PR → comment Building → Ready → the HTTPS link loads.
2. Push → the comment edits in place.
3. Break the build → the old preview stays and the failure tail is visible.
4. Fork PR → nothing happens until the label is added by a maintainer.
5. Close → everything is gone (`ephemeral previews` is empty;
   `docker ps -a --filter label=ephemeral.managed=true` is empty).
6. Reboot the host → `ephemeral doctor` passes and the previews are back or
   reconciled.

---

## 4. Sequencing and effort

```text
A0 ─ A1 ─ A2 ─ A3 ─ A5 ─ A6 ─ A7 ─ A8      (independent PRs; A4 after A2)
                 │
   decisions Q1–Q5
                 │
B1 ─ B2 ─ B4 ─ B5 ─ B3 ─ B6 ─ B7           (B2 is the big one; B3 needs Q1)
                 │
C1 ─ C2 ─ C3 ─ C4 ─ C5 ─ C6                (C6 can start right after B2)
```

| Phase | Effort |
|---|---|
| A | ~2 dev-days |
| B | ~5–7 |
| C | ~5 |
| D | as needed |

The critical path to "a reviewer clicks a link and it works" is
A1–A2 → B1 → B2 → B3 → B4.

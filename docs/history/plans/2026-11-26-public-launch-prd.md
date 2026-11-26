# Ephemeral v0.1.0 — Public Launch PRD

**Status:** approved 2026-11-26 (D1–D4 accepted; platform line amended) · 2026-11-26 · based on `main` @ `acf3e9d`
**Replaces:** `docs/PRE-PUBLICATION-CHECKLIST.md`, which predates V2 and is
partly stale. §8 below becomes the launch gate.

---

## 0. Decisions to confirm before development starts

| # | Question | Recommendation |
|---|---|---|
| D1 | **Rewriting history in place doesn't fully hide your personal email.** 106 of the 127 commits use it. GitHub keeps every PR's original commits (`refs/pull/N/head`) forever, and you can't delete them. After a force-push, the 18 PR pages would still show those commits once the repo is public. Only GitHub Support can purge them. | **Rewrite the history, then publish it to a fresh repo** named `ephemeral`. The current repo is renamed `ephemeral-archive` and stays private. The full commit history is kept, with clean emails. Only the old PR and issue pages stay behind in the archive. |
| D2 | **Tags `v1.0.0` and `v1.0.1` already exist**, but only privately. A public `v0.1.0` after them would make version order go backwards. | **Drop both tags** in the fresh repo; `v0.1.0` becomes the first tag. The CHANGELOG keeps the earlier entries under "Pre-release history". |
| D3 | **Internal planning docs** (`docs/superpowers/`, `STATUS-2026-11-23.md`, `VALIDATION.md`, `testing-phase4.md`). | **Move them to `docs/history/`** after a scrub for personal and internal references. They show how the design evolved and are useful to contributors. |
| D4 | **Code of conduct** | **Add the Contributor Covenant 2.1.** Reports go through GitHub, so no email address is published. |

Everything else below follows the answers you already gave (§1).

---

## 1. Interview decisions (2026-11-26)

| Topic | Decision |
|---|---|
| Audience | Self-hosters and small teams running it on their own server for their own repos |
| License | Apache-2.0 |
| Maintenance | Best-effort: issues and PRs welcome, tagged releases, no response-time promise |
| Git email | Remove the personal email from history before publishing (see D1) |
| Supported platform | **Supported:** Linux x86_64 (Ubuntu/Debian), tested before every release. **Best effort:** macOS and Windows through Docker Desktop, for evaluation and development. Network isolation (W2.2) is not guaranteed there, so the docs say not to use them for untrusted fork PRs. arm64 isn't supported. |
| Live test | Linux VM or server, behind a Cloudflare Tunnel on your Cloudflare domain |
| v0.1 scope | Must include **network isolation**. Per-repo secrets, zero-downtime rebuilds and the dashboard move to the roadmap (§7). |
| Install | Tagged releases and a prebuilt backend image on GitHub Container Registry (GHCR) |
| First version | `v0.1.0`: early software, and breaking changes are allowed before 1.0 |
| Vulnerability reports | GitHub private vulnerability reporting; no email published |

---

## 2. Product summary

**Ephemeral** gives every pull request its own live preview.

- **What happens:** a PR is opened → the repo's Docker Compose stack, or its
  Dockerfile, is built on the operator's server → a unique HTTPS URL is posted
  as a single PR comment that keeps itself up to date.
  - Pushes rebuild the preview, and a failed build keeps the last good version.
  - Closing the PR deletes everything.
- **Who:** an operator (one person or a small team) with a Linux server and a
  domain, on their own GitHub repos.
- **Why self-hosted:** the code never leaves the operator's machine, there's no
  per-seat SaaS cost, and it works with any Compose app.

### Users

| Role | What they do | What they must never be able to do |
|---|---|---|
| **Operator** | Installs it, creates the GitHub App, picks the ingress mode, sets policy | — |
| **PR author** (teammate, or a fork contributor if allowed) | Opens PRs and pushes commits | Reach the backend's secrets, the Docker socket, the database, the host's LAN, cloud metadata, or another preview |
| **Reviewer** | Clicks the preview link, from any device | — |

### Core user story (the launch has to make this work)

> As an operator, I start a fresh Linux VM and follow only the README:
> 1. Install a tagged release.
> 2. Run `ephemeral init` to create the GitHub App.
> 3. Paste a Cloudflare Tunnel token.
>
> When a teammate opens a PR on a private repo, a single PR comment shows
> "Building", then "Ready" with an HTTPS link that opens on my phone. A push
> updates the same comment. Closing the PR leaves nothing behind. A reboot
> brings everything back.

---

## 3. Goals and non-goals

**Goals for v0.1.0**

1. Someone who has never seen the repo can install and use it from the README
   alone.
2. Running other people's PR code is contained:
   - no reach into the backend, other previews or the host's LAN;
   - documented warnings for anything that can't be contained.
3. Legal and repo hygiene: a license, no personal data in history, a security
   policy, contributor docs.
4. Repeatable releases: tagged versions, a published image and a working
   upgrade command.
5. One recorded live run on the supported platform.

**Non-goals for v0.1.0:**
- multi-host or Kubernetes deployments, and forges other than GitHub;
- official macOS/Windows support (best effort via Docker Desktop only) and arm64;
- a hosted or paid version;
- per-repo secrets, zero-downtime rebuilds, the dashboard (see §7).

---

## 4. Launch requirements

Each requirement has an ID and an acceptance check. **M** = must-have for
v0.1.0, **S** = should-have (ships if it's ready, otherwise it moves to the
roadmap).

### W1 — Repository, legal and privacy

| ID | Pri | Requirement | Done when |
|---|---|---|---|
| W1.1 | M | Apache-2.0 `LICENSE` at the root; README license section; replace the "private project" line | GitHub shows "Apache-2.0" in the repo sidebar |
| W1.2 | M | Repo-local git identity set to your GitHub noreply address, **before any further commits** | `git config user.email` in the repo returns the noreply address |
| W1.3 | M | History rewrite with `git filter-repo`: every author and committer email becomes the noreply address. In the same pass, drop the once-committed `.venv-task/` blobs, which are most of today's 33 MB `.git` folder. | `git log --all --format='%ae%n%ce' \| sort -u` shows only noreply addresses; `.git` is under 10 MB |
| W1.4 | M | Secret sweep of the full history with `gitleaks` | Zero findings, or each finding explained as a test fixture |
| W1.5 | M | Personal-info sweep of the files, as well as the history: paths, emails, private hostnames and workspace references, in docs and code comments | `git grep` for names, emails and home paths only matches the intended attribution |
| W1.6 | M | Fresh public repo (D1): push the rewritten `main`, plus the `v0.1.0` tag once it exists. The old repo becomes the private `ephemeral-archive`. | The new repo has one branch (`main`) and no `fm/*` branches |
| W1.7 | M | Internal docs moved and scrubbed (D3) | `docs/` top level holds only user-facing docs |
| W1.8 | S | `CODE_OF_CONDUCT.md` (D4) | Present and linked from CONTRIBUTING |

### W2 — Security and isolation

| ID | Pri | Requirement | Done when |
|---|---|---|---|
| W2.1 | M | **Previews can't reach each other.** Each preview's web service gets its own proxy network, and the backend connects Traefik to it when the preview is created and disconnects it on teardown. The shared `ephemeral-proxy` network is kept only for Traefik, the backend and cloudflared. | e2e: from preview A, connecting to preview B's container IP or hostname fails, and B still serves through Traefik |
| W2.2 | M | **Previews can't reach the LAN, the host or cloud metadata, at runtime or during builds.** A small `egress-guard` service in the stack installs firewall rules on the host for preview networks and the build network: drop traffic to 10/8, 172.16/12, 192.168/16, 169.254/16 and the host, but allow replies and public internet. It must be idempotent, survive restarts, and be removable with `ephemeral stop --purge`. | e2e on a Linux runner: from a preview, and from a `RUN` step in a PR Dockerfile, `curl` to a LAN address, `169.254.169.254` and the host gateway fails, while `curl https://example.com` succeeds. `/health` reports the guard's state. |
| W2.3 | M | Guard fails closed: with ingress set to anything but `local`, previews don't build unless the guard is active, or the operator sets `EPHEMERAL_ALLOW_UNGUARDED=true` (which also logs a warning) | Unit and e2e tests |
| W2.4 | M | **Fork label check is airtight.** At build time, look up who added `ephemeral:preview` (issue events API) and verify they have write, maintain or admin access. Today this is checked only on the `labeled` event, so a triage user could keep a label that later builds. | A test where a triage-role user applies the label → no build |
| W2.5 | M | `SECURITY.md`: private reporting through GitHub; supported versions (latest release only); scope; acknowledgement target (best-effort, 7 days) | You enable "Private vulnerability reporting" in the repo settings |
| W2.6 | M | **Threat model** in plain language (`docs/SECURITY-MODEL.md`), linked from the README's first screen | Covers: the backend controls the Docker socket (effectively root on the host), so use a dedicated VM; what PR code can and can't do; fork policy; public previews unless auth is enabled |
| W2.7 | M | Release-candidate security review: an adversarial review of the RC commit covering the webhook, policy filters, override, isolation, installer and CLI | Zero unresolved high or critical findings, recorded in `docs/history/` |
| W2.8 | S | Installer preflight warns when the host doesn't look dedicated (other containers running, a desktop session) | Shown once, can be skipped |

### W3 — Distribution, versioning and upgrades

| ID | Pri | Requirement | Done when |
|---|---|---|---|
| W3.1 | M | One version source: `0.1.0`, shown by `/health`, the CLI (`ephemeral --version`) and the image labels | A test asserts all three match |
| W3.2 | M | **Release workflow** on `v*` tags builds the backend image for `linux/amd64` with SBOM and provenance and pushes it to `ghcr.io/<owner>/ephemeral-backend:<version>`. It then creates a GitHub Release whose notes come from that version's CHANGELOG section. | Pushing a test tag on a fork produces an image anyone can pull anonymously, and a release |
| W3.3 | M | `docker-compose.yml` uses the published image, `ghcr.io/…:${EPHEMERAL_VERSION}`. A `docker-compose.dev.yml` override keeps `build: ./backend` for development. | A fresh install never builds the backend image |
| W3.4 | M | **Canonical install command**, documented once (no `curl \| bash` at launch): `git clone --branch v0.1.0 https://github.com/<owner>/ephemeral && cd ephemeral && ./installer/install.sh` | README, landing page and release notes show exactly the same string |
| W3.5 | M | **Installer preflight**: Linux x86_64 (on macOS/Windows/arm64: warn that it's best effort and isolation isn't guaranteed, then continue), Docker ≥ 24, Compose ≥ 2.24 (`!reset` needs it), ≥ 20 GB free disk, ports 80/443 free (or tunnel mode) | Each failure prints a fix |
| W3.6 | M | **`ephemeral update`** moves to the latest release tag, not `main` (`--to vX.Y.Z` to pick one): it pulls the images, restarts, and the migrations run themselves | CI job: install the previous tag, update, `/ready` is 200 |
| W3.7 | S | Dependabot for pip, Docker image tags and GitHub Actions, weekly | `.github/dependabot.yml` |

### W4 — Docs and onboarding

| ID | Pri | Requirement | Done when |
|---|---|---|---|
| W4.1 | M | **README rewrite**, first screen:<br>• what it is and who it's for<br>• a 30-second "how it works"<br>• requirements: a Linux x86_64 VM (2 vCPU, 4 GB RAM, 40 GB disk), a domain, a GitHub account<br>• a security warning linking to the threat model<br>• the quick start using a Cloudflare Tunnel<br>Then: the other ingress modes, the CLI, configuration and known limitations. | Someone who hasn't seen the repo can follow it unaided (that's the live test, W6) |
| W4.2 | M | **Known limitations** section:<br>• Linux x86_64 is the supported platform; macOS/Windows via Docker Desktop are best effort, without the isolation guarantee<br>• one host<br>• no per-repo secrets yet, so apps that need env vars won't start<br>• a push causes a short outage<br>• previews are public unless basic auth or Cloudflare Access is set | Present in the README |
| W4.3 | M | `CONTRIBUTING.md`: dev setup, test gate, commit style (Conventional Commits), PR checklist; DCO sign-off not required | Present |
| W4.4 | M | Issue templates for bugs (version, OS, Docker version, redacted logs) and features, plus a config pointing security reports to SECURITY.md; a PR template | `.github/ISSUE_TEMPLATE/`, `.github/pull_request_template.md` |
| W4.5 | M | Bring the docs in line with V2. Today `OPERATOR-RUNBOOK.md`, `GITHUB-APP.md`, `INGRESS.md` and `E2E.md` still mention the single-image flow and old router names. | No doc mentions removed features |
| W4.6 | M | CHANGELOG restarted at a `0.1.0` entry; older entries go under "Pre-release history" | Present |
| W4.7 | S | `docs/CONFIGURATION.md`: one table of every env var, with its default and meaning, generated from `config.py` and checked in CI | CI fails if a setting is missing from the table |
| W4.8 | S | Landing page (`frontend/`) shows the canonical install command; hosting it (GitHub Pages) is optional | The copy button copies exactly W3.4's string |

### W5 — Quality gates

| ID | Pri | Requirement | Done when |
|---|---|---|---|
| W5.1 | M | CI green on `main`: tests (95% gate), lint, image, e2e, plus the new isolation checks (W2.1, W2.2) | All jobs green on the release commit |
| W5.2 | M | Add `ruff` (a minimal config) to CI and fix its findings; `mypy` stays post-launch | The lint job runs ruff |
| W5.3 | M | Fix the known gaps:<br>• a reconciler rebuild resets the preview's 7-day expiry clock<br>• the teardown metric only counts closes, because jobs don't carry a reason (add `jobs.reason` plus an Alembic revision `0002`) | Tests for both |
| W5.4 | M | Branch protection on `main` in the new repo: require CI and block force-pushes | Set in the repo settings (you approve the change) |
| W5.5 | S | Remove stale notes: the `attach_traefik` and single-image references in `AGENTS.md` and code comments | `git grep attach_traefik` matches nothing outside `docs/history/` |

### W6 — Live validation (the release gate)

Run on a **Linux x86_64 VM**, with a **Cloudflare Tunnel** on your domain,
installed from the release candidate tag **using only the README**.

| ID | Scenario | Pass when |
|---|---|---|
| W6.1 | Fresh install, `ephemeral init`, tunnel token | `ephemeral doctor` passes |
| W6.2 | PR on a **private** repo | A single comment: Building → Ready; the HTTPS link opens on your phone (cellular, not Wi-Fi) |
| W6.3 | Push a change | The same comment updates, and the new content is served |
| W6.4 | Push a broken build | The comment shows the reason and log tail, and the old version is still served |
| W6.5 | Fork PR, without the label → with a maintainer's label | Nothing happens → the preview builds |
| W6.6 | Isolation, from inside the preview | LAN, metadata and other previews are unreachable; the internet is reachable |
| W6.7 | Close the PR | `ephemeral previews` is empty; no containers, volumes or images labeled `ephemeral.managed` remain |
| W6.8 | Reboot the VM mid-life | The stack comes back and previews are reconciled |
| W6.9 | `ephemeral update` from the previous RC to the final tag | `/ready` is 200 and the previews survive |

Results are recorded in `docs/history/VALIDATION-v0.1.0.md`.

---

## 5. Who does what

**You** (account-side; I can't do these):

1. Provide a Linux x86_64 VM (any provider, or a spare box) that I can reach
   over SSH, or that you run commands on.
2. Make sure your domain is on Cloudflare. Create a Tunnel and give me its
   token; the walkthrough is in `docs/INGRESS.md`.
3. Use a test GitHub App on the VM (`ephemeral init` creates it in one browser
   step), plus one private test repo and one fork for W6.5.
4. After I prepare the rewritten history, approve the repo switch-over:
   - rename the current repo to `ephemeral-archive`;
   - create the new `ephemeral` repo.
5. Enable private vulnerability reporting and branch protection, check that
   2FA is on, and flip the new repo to public.

**Me** (Claude): W1–W5 implementation, the W2.7 review, preparing the history
rewrite, and driving W6 with you.

---

## 6. Milestones

| Milestone | Contents | Runs in parallel? |
|---|---|---|
| **M1: Groundwork** | W1.2 (git identity, first), W1.1, W1.5, W1.7–1.8, W4.3–4.4, W4.6, W2.5–2.6 | Yes: docs-only agents |
| **M2: Isolation and trust** | W2.1–2.4, W2.8 (with e2e checks) | One agent: it touches the pipeline |
| **M3: Releases** | W3.1–3.7, W5.2–5.3, W5.5 | Yes, beside M2 (different files) |
| **M4: Docs pass** | W4.1–4.2, W4.5, W4.7–4.8 | After M2/M3, so the docs describe the final behavior |
| **M5: Release candidate** | Tag `v0.1.0-rc.1` (in the private repo), W2.7 review, fixes | — |
| **M6: Live validation** | W6 on the VM | Needs your VM and tunnel |
| **M7: Publish** | W1.3–1.4, W1.6 rewrite → new repo → tag `v0.1.0` → W3.2 release → W5.4 → flip to public | Needs your approvals |

M1–M4 can run in one development session. How long M6 takes mostly depends
on how quickly the VM and the tunnel are ready.

---

## 7. Post-launch roadmap (not in v0.1)

1. Per-repo secrets: operator-provided env vars per repo, never given to fork PRs.
2. Zero-downtime (blue/green) rebuilds.
3. Read-only web dashboard behind GitHub login.
4. arm64 images and support.
5. `.ephemeral.yml`, read from the base branch: web service, port, health path.
6. Signed images (cosign) and a `curl | bash` installer.
7. `mypy --strict` on `app/services`.
8. A docs site.

---

## 8. Launch checklist (definition of done)

- [ ] D1–D4 confirmed
- [ ] Every **M** requirement in W1–W5 merged; CI green on the release commit
- [ ] W2.7 review: no open high or critical findings
- [ ] W6.1–W6.9 pass on the VM and are recorded
- [ ] History rewritten and verified (W1.3, W1.4), and the new repo created
      (W1.6)
- [ ] `v0.1.0` tagged; the release is published; the GHCR image pulls
      anonymously
- [ ] Private vulnerability reporting on, branch protection on, 2FA confirmed
- [ ] Repo public; the README quick start re-checked from a logged-out browser

---

## 9. Risks

| Risk | Mitigation |
|---|---|
| The firewall guard behaves differently across distros (iptables vs nftables, ufw) | Use the `iptables-nft` compatibility layer; test on Ubuntu 24.04 in CI and on the VM; the guard reports its state through `/health` |
| BuildKit `RUN` steps use a network the guard doesn't cover | W2.2's acceptance test includes a `RUN` step; if needed, builds go through a dedicated builder on a guarded network |
| A stranger runs it on a laptop that holds personal data | Threat model on the README's first screen, an installer warning (W2.8), and the "dedicated VM" requirement stated everywhere |
| A personal email resurfaces through old PR refs | D1: fresh public repo; the old repo stays private |
| Low disk on the dev Mac blocks local Docker work | Heavy validation runs on CI and the VM, not the Mac |

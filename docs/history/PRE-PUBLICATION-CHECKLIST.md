> **Superseded** by `plans/2026-11-26-public-launch-prd.md` (the v0.1.0 launch PRD); kept for history only.

# Pre-Publication Checklist

Gate for the day the Ephemeral repository goes from private to public. Nothing
here blocks development today; every item must be checked off before the repo
visibility flips or the install one-liner is published anywhere.

> **Audit status.** A narrow adversarial security review of v1.0.0 ran in
> a separate workspace (the report is not vendored into the repo). Headline findings and
> their resolution:
>
> - **CRITICAL-1 — blank `GITHUB_WEBHOOK_SECRET` accepted forged
>   signatures** → fixed: fail-closed at startup (`/webhook` 503),
>   per-delivery rejection, installer/CLI refusal.
> - **CRITICAL-2 — PR-supplied compose ran with unfiltered Docker
>   privileges; `ephemeral.harden=false` was PR-author-settable** → fixed:
>   compose privilege filter with server-side trusted-repo allowlist;
>   harden opt-out gated on server allowlist; bind mounts stripped from
>   recreated web containers.
> - **HIGH-1 — preview network naming broken by default / shared bridge
>   with backend+Postgres when "fixed"** → fixed: explicit
>   `ephemeral-proxy` network for previews+Traefik; backend+DB moved to a
>   separate `ephemeral-control` network previews never join.
>
> Remaining lower-severity notes from that review are folded into §1 below.
> Before publication, re-run the same review against final HEAD (§3).

---

## 1. Wide audit — security & abuse review

Each item needs an explicit pass/fail note *against the commit that will be
published*, not against an older revision.

### 1.1 Multi-tenant isolation

- [ ] **Preview hostname scoping cannot collide.** Confirm
      `pr-{n}-{sanitized-repo}` sanitization (`[a-zA-Z0-9-]`, 64-char cap)
      prevents one tenant's PR from routing to another's container, including
      crafted repo names (`owner/re` vs `owner/re-x`, unicode/homoglyph names,
      names differing only in stripped characters). The narrow audit verified
      payload fields are coerced/charset-filtered; re-confirm at final HEAD.
- [ ] **Traefik router namespacing holds under concurrency.** Router/service
      names embed scope+PR number (`preview-{scope}-{n}`); verify two repos
      cannot overwrite each other's routes via label injection through their
      own compose files.
- [ ] **Network isolation between previews.** Previews share the
      `ephemeral-proxy` bridge (required for Traefik) plus their own compose
      project network; backend+Postgres are on a separate
      `ephemeral-control` network previews never join. Remaining question:
      can preview A still reach preview B directly by IP on the proxy net?
      Document whether that is acceptable for the threat model.
- [ ] **Container hardening defaults verified live** (single-image flow and
      recreated compose web containers): `cap_drop=ALL`,
      `no-new-privileges`, read-only rootfs, `user=1000:1000`, `pids_limit`,
      tmpfs `/tmp`. The `ephemeral.harden=false` escape hatch is now honored
      only for repos on `EPHEMERAL_HARDEN_OPTOUT_REPOS` and bind mounts are
      stripped from recreated web containers — verify both live.
- [ ] **Docker socket blast radius bounded.** The backend requires
      `/var/run/docker.sock` mounted read-write (effectively host root);
      the socket is also reachable by PR-built images unless compose files
      mount it themselves — those are rejected by the privilege filter.
      Enumerate mitigations: socket-proxy option, dedicated VM, documented
      warning in README + OPERATOR-RUNBOOK prereqs.
- [ ] **Webhook trust boundary.** HMAC-SHA256 verification rejects tampered
      payloads (401); blank secrets fail closed end-to-end;
      `X-GitHub-Delivery` replay cache (bounded LRU + TTL) rejects
      duplicates per repo. Decide whether a timestamp/tolerance policy is
      additionally wanted.
- [ ] **Teardown completeness.** Compose teardown runs `down -v`; single-image
      teardown removes containers and images. Verify no orphaned volumes,
      networks, or build caches accumulate cross-tenant (see
      `scripts/smoke-check.sh` leftover scan).
- [ ] **Secrets hygiene.** `.env` (600, installer-written) is gitignored;
      private key mounted read-only at a fixed internal path; logs never echo
      secrets; DB credentials are throwaway defaults documented as such.

### 1.2 Fake-installer / distribution abuse

The project will be installed by pasting commands from the internet — the
classic supply-chain target.

- [ ] **Install command integrity.** Decide and document the canonical install
      invocation(s) exactly once (README, landing page, release notes) so
      typosquatted variants are easy to distinguish. The audit's posture:
      bless `git clone` + run; keep the curl|sh form reserved (see §2.1).
- [ ] **curl|sh safety posture.** If the piped form is enabled (see §2.1),
      document what it executes, keep the script idempotent, and make it fail
      closed rather than prompting mid-pipe where possible.
- [ ] **Release pinning.** Tag releases; consider documenting a pinned-install
      variant (`--branch vX.Y.Z`) so users can avoid moving `main`.
- [ ] **Repo takeover / rename risk.** After publication the GitHub org/repo
      name becomes infrastructure: enable 2FA on the owner account, avoid
      transferring the repo, monitor for lookalike forks offering
      "installers".
- [ ] **No secrets in history.** Before flipping visibility, sweep git history
      for keys/webhook secrets (e.g. `git log -p | grep` + gitleaks/trufflehog
      run). Rotate anything ever committed, even once.
- [ ] **Installer prompt injection.** Installer reads prompts from `/dev/tty`;
      confirm hostile terminal environments cannot pre-fill values silently
      (the audit found no silent pre-fill path; re-confirm).

### 1.3 Public security promises & docs

- [ ] **SECURITY.md** exists (see §2.4) and states supported versions,
      response targets, and a private disclosure channel.
- [ ] **Threat model documented** in plain language: who runs Ephemeral (the
      host operator), what PR authors can and cannot affect, what a malicious
      Dockerfile/compose file may do to the host.
- [ ] **License declared** (see §2.2) so users know their rights before
      installing.
- [ ] **Version support policy**: which releases receive security fixes
      (latest major only, or N-1).

---

## 2. Docs flips required at publication

Mechanical changes to apply in the publication PR itself.

### 2.1 Restore the landing-page one-liner

`frontend/index.html` currently advertises the checkout form:

```
git clone https://github.com/jkerketta/ephemeral.git && cd ephemeral && ./installer/install.sh
```

`installer/install.sh` reserves the piped form for publication day:

```sh
curl -fsSL https://raw.githubusercontent.com/jkerketta/ephemeral/main/installer/install.sh | bash
```

- [ ] Decide which form is primary post-publication.
- [ ] Update `frontend/index.html` `#install-command` (`data-command` attribute
      AND visible text) if the curl|sh form becomes primary.
- [ ] Update README §Quick start to match byte-for-byte.
- [ ] Re-run the offline-render check (VALIDATION §1.8): copy button must copy
      exactly the new string.
- [ ] Verify the raw.githubusercontent URL returns 200 for `main` after flip.

### 2.2 Add LICENSE

No LICENSE file exists today ("private project" note in README). Choose
(BSD-3-Clause / Apache-2.0 / MIT recommended for self-hosted infra tools):

- [ ] Add root `LICENSE`.
- [ ] Remove the README line *"This is a private project. See the repo for
      contribution details."* and replace with the license badge/statement.
- [ ] Mention the license in `CHANGELOG.md`.

### 2.3 Add CONTRIBUTING.md

- [ ] Dev setup (clone → `.env.example` → `.env` → `docker compose up` →
      `./installer/setup-cli.sh`).
- [ ] Test gate: `cd backend && python -m pytest --cov=app` (coverage ≥ 90%
      per VALIDATION §1.1), plus `bash -n` on installer scripts and
      `shellcheck scripts/smoke-check.sh`.
- [ ] Conventional-commit / PR conventions matching existing history
      (`docs:`, `feat:`, `release:` prefixes observed).
- [ ] DCO/sign-off or CLA decision.

### 2.4 Add SECURITY.md (`.github/SECURITY.md`)

- [ ] Private reporting channel (GitHub security advisories preferred over
      email until an address exists).
- [ ] Supported versions table (start with: latest tag only).
- [ ] Scope statement: what counts as in-scope (installer, backend webhook
      handling, preview isolation, Traefik config) vs out-of-scope (host OS
      hardening, Docker daemon bugs).
- [ ] Disclosure timeline commitment (e.g. acknowledge ≤ 72h, fix target 90d).

### 2.5 Add issue templates (`.github/ISSUE_TEMPLATE/`)

- [ ] `bug_report.yml`: version (`docker compose exec ephemeral cat /app/app/version.py`
      or `/health` output), host OS, Docker version, logs attachment guidance,
      reminder to redact `.env` values.
- [ ] `feature_request.yml`.
- [ ] `config.yml` with contact_links pointing to discussions (if enabled) and
      SECURITY.md for vulnerabilities ("please do not open public issues for
      security reports").

---

## 3. Final gate

- [ ] **Re-run the narrow audit against final HEAD.** Once every §1–§2 item is
      done and the publication commit is cut, re-execute the same adversarial
      security review against that exact commit and record a dated addendum:

      > Append "Re-audit @ <sha>, <date>: N findings, M resolved, K
      > accepted" to the vendored status block at the top of this file —
      > publication is blocked until it shows zero unresolved high/critical
      > findings.

- [ ] Full local validation suite green (VALIDATION §1–§2).
- [ ] Live-host validation green on the release candidate
      ([OPERATOR-RUNBOOK](../OPERATOR-RUNBOOK.md) end-to-end incl.
      `smoke-check.sh --with-preview`).
- [ ] Publication PR merged; repo visibility flipped; landing page and README
      one-liner verified from a clean machine outside the dev network.

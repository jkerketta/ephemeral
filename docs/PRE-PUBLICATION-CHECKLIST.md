# Pre-Publication Checklist

Gate for the day the Ephemeral repository goes from private to public. Nothing
here blocks development today; every item must be checked off before the repo
visibility flips or the install one-liner is published anywhere.

> **Source of truth pending.** The findings below are structural placeholders
> derived from a repo walkthrough. They must be reconciled against the narrow
> security audit at
> [`data/ephemeral-security-audit/report.md`](../data/ephemeral-security-audit/report.md)
> once that report exists.
>
> **TODO(audit-report):** import concrete findings, severities, and evidence
> links from `data/ephemeral-security-audit/report.md` into §1–§3 and delete
> this paragraph when the report lands.

---

## 1. Wide audit — security & abuse review

Each item needs an explicit pass/fail note *against the commit that will be
published*, not against an older revision.

### 1.1 Multi-tenant isolation

- [ ] **Preview hostname scoping cannot collide.** Confirm
      `pr-{n}-{sanitized-repo}` sanitization (`[a-zA-Z0-9-]`, 64-char cap)
      prevents one tenant's PR from routing to another's container, including
      crafted repo names (`owner/re` vs `owner/re-x`, unicode/homoglyph names,
      names differing only in stripped characters). TODO(audit-report): cite
      fuzzing results if present.
- [ ] **Traefik router namespacing holds under concurrency.** Router/service
      names embed scope+PR number (`preview-{scope}-{n}`); verify two repos
      cannot overwrite each other's routes via label injection through their
      own compose files.
- [ ] **Network isolation between previews.** All previews share the single
      `ephemeral` bridge network (required for Traefik). Document or fix:
      can preview A reach preview B directly by container name/IP? Is that
      acceptable for the threat model? TODO(audit-report).
- [ ] **Container hardening defaults verified live** (single-image flow and
      recreated compose web containers): `cap_drop=ALL`,
      `no-new-privileges`, read-only rootfs, `user=1000:1000`, `pids_limit`,
      tmpfs `/tmp`. Confirm the `ephemeral.harden=false` escape hatch is
      documented as dangerous and not settable by untrusted PR content alone.
- [ ] **Docker socket blast radius bounded.** The backend requires
      `/var/run/docker.sock` (effectively host root). Enumerate mitigations:
      socket-proxy option, dedicated VM, documented warning in README +
      OPERATOR-RUNBOOK prereqs. TODO(audit-report): severity of socket-as-root.
- [ ] **Webhook trust boundary.** HMAC-SHA256 verification rejects tampered
      payloads (401); installation ID is not trusted without signature;
      replay behavior assessed. TODO(audit-report): timestamp/tolerance policy.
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
      typosquatted variants are easy to distinguish. TODO(audit-report):
      confirm which forms are blessed (git clone + run vs curl|sh).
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
      confirm hostile terminal environments cannot pre-fill values silently.
      TODO(audit-report).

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
      done and the publication commit is cut, re-execute the audit procedure
      that produced `data/ephemeral-security-audit/report.md` against that
      exact commit and record a dated addendum section in the report:

      > TODO(audit-report): append "Re-audit @ <sha>, <date>: N findings,
      > M resolved, K accepted" — publication is blocked until this line
      > shows zero unresolved high/critical findings.

- [ ] Full local validation suite green (VALIDATION §1–§2).
- [ ] Live-host validation green on the release candidate
      ([OPERATOR-RUNBOOK](./OPERATOR-RUNBOOK.md) end-to-end incl.
      `smoke-check.sh --with-preview`).
- [ ] Publication PR merged; repo visibility flipped; landing page and README
      one-liner verified from a clean machine outside the dev network.

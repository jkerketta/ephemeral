# Releasing Ephemeral

A release is a `vX.Y.Z` tag (`vX.Y.Z-rc.N` for a prerelease). Pushing it
runs [`.github/workflows/release.yml`](../.github/workflows/release.yml),
which:

1. checks that the tag equals `v` + `backend/app/__init__.py` `__version__`
   and that `CHANGELOG.md` has a section for that version;
2. builds and pushes `ghcr.io/<owner>/ephemeral-backend:<version>` (plus
   `:latest` for a stable release), linux/amd64, with an SBOM and max
   provenance;
3. signs the pushed digest keylessly with cosign (Sigstore) and verifies
   the signature;
4. creates the GitHub Release: the CHANGELOG section, the install command,
   the image digest and a `cosign verify` command.

The job runs in the `release` environment, so it waits for a required
reviewer before it gets any secret or token. Every action is pinned to a
full commit SHA (with a `# vX.Y.Z` comment Dependabot keeps current).

## One-time repository setup

Do these once, as a repository admin, before the first release.

### 1. The `release` environment with required reviewers

Settings → Environments → **New environment** → name it `release`.

- **Required reviewers:** add yourself (and any co-maintainer). The publish
  job pauses until one of them approves the run.
- **Prevent self-review:** enable it if there is more than one maintainer.
- **Deployment branches and tags:** choose **Selected branches and tags**
  and add a tag rule `v*`, so only release tags can use the environment.

The workflow needs no environment secrets: GHCR uses `GITHUB_TOKEN` and
signing uses the job's OIDC token.

### 2. A tag ruleset: only admins create `v*` tags

Settings → Rules → Rulesets → **New ruleset** → **New tag ruleset**.

- **Name:** `release tags`; **Enforcement:** Active.
- **Target tags:** Add target → Include by pattern → `v*`.
- **Bypass list:** add the **Repository admin** role (always allow).
- **Rules:** enable **Restrict creations**, **Restrict updates** and
  **Restrict deletions** (also **Block force pushes**).

Only admins can then create, move or delete a release tag, so nobody else
can trigger a publish, and a published tag cannot be moved to other code.

### 3. Make the GHCR package public (after the first push)

New GHCR packages are private, so installs cannot pull the image until you
change that. After the first release run:

GitHub profile → **Packages** → `ephemeral-backend` → **Package settings**
→ **Change visibility** → **Public**. Under **Manage Actions access**, make
sure this repository has **Write** (it is added on the first push).

The release workflow prints a warning when the image is not anonymously
pullable. `ephemeral start` (release mode) pulls the image every time, and
it stops with a clear error if the image cannot be pulled and is not
already on the host.

## Release checklist

1. **Bump the version** in every copy. `backend/tests/test_versioning.py`
   (and `test_config_docs.py` for the install command) fail CI on any miss:
   - `backend/app/__init__.py`: `__version__ = "X.Y.Z"` (the source);
   - `backend/Dockerfile`: `ARG EPHEMERAL_VERSION=X.Y.Z`;
   - `docker-compose.yml`: both `${EPHEMERAL_VERSION:-X.Y.Z}` image defaults
     (`ephemeral` and `egress-guard`);
   - `installer/install.sh`: the header comment, `INSTALL_COMMAND` and the
     usage text (`git clone --branch vX.Y.Z ...`);
   - `README.md` and `frontend/index.html`: the install command (and the
     version badge);
   - `CANONICAL_INSTALL` in `backend/tests/test_versioning.py` and
     `backend/tests/test_config_docs.py`.
   `installer/ephemeral-cli.py` derives its install command from
   `__version__`, so it needs no edit.
   Also check the version mentioned in `docs/SECURITY-MODEL.md`,
   `docs/OPERATOR-RUNBOOK.md` (the sample `/health` output) and the bug
   report template placeholder.
2. **CHANGELOG.md:** add a `## [X.Y.Z] - YYYY-MM-DD` section (the release
   notes are that section, extracted by `scripts/changelog-section.py`).
3. **Infrastructure images:** if you bump Traefik, Postgres or cloudflared,
   update both the tag and the `@sha256:` digest in `docker-compose.yml`
   (`test_compose_env_passthrough.py` refuses an unpinned image). Use the
   manifest-list (index) digest:
   `docker buildx imagetools inspect traefik:vX.Y.Z` → `Digest:`.
4. **Run the checks** locally: the test suite (95% coverage gate), ruff,
   shellcheck and `docker compose config -q` (see `AGENTS.md`).
5. **Merge to `main`**, then tag the merge commit as an admin and push it:

   ```sh
   git tag -a vX.Y.Z -m "Ephemeral vX.Y.Z"
   git push origin vX.Y.Z
   ```

6. **Approve the run** in Actions → Release → *Review deployments*.
7. **Check the release:** the notes show the digest; run the `cosign verify`
   command from them (below) and `ephemeral update --to vX.Y.Z` on a test
   host.

## Verifying an image

Install [cosign](https://docs.sigstore.dev/cosign/system_config/installation/)
(v2 or later). Use the digest from the release notes, not a tag (tags are
mutable):

```sh
cosign verify ghcr.io/jkerketta/ephemeral-backend@sha256:<digest> \
  --certificate-identity https://github.com/jkerketta/ephemeral/.github/workflows/release.yml@refs/tags/vX.Y.Z \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

A pass proves the image was signed by this repository's release workflow
running for that tag, with the signature recorded in the public Rekor
transparency log. To accept any release tag, use
`--certificate-identity-regexp '^https://github\.com/jkerketta/ephemeral/\.github/workflows/release\.yml@refs/tags/v'`
instead of `--certificate-identity`.

To check that a running install uses the signed image:

```sh
docker image inspect --format '{{index .RepoDigests 0}}' \
  ghcr.io/jkerketta/ephemeral-backend:X.Y.Z
```

The digest it prints must equal the one in the release notes.

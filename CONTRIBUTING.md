# Contributing to Ephemeral

Thanks for helping. Ephemeral is maintained on a best-effort basis: issues and
pull requests are welcome, but there is no response-time promise.

By participating you agree to the [Code of Conduct](./CODE_OF_CONDUCT.md).
Contributions are licensed under the project's [Apache-2.0 license](./LICENSE).
No DCO sign-off or CLA is required.

## Security reports

Do **not** open a public issue for a vulnerability. Use GitHub's private
vulnerability reporting; see [SECURITY.md](./SECURITY.md). If your change
touches the compose privilege filter, networking or the egress guard, read
[docs/SECURITY-MODEL.md](./docs/SECURITY-MODEL.md) first: those rules must be
extended, never loosened.

## Development setup

```bash
python3 -m venv .venv-task
.venv-task/bin/pip install -r backend/requirements.txt
```

Run the backend tests (the coverage gate is **95 %** total):

```bash
cd backend && ../.venv-task/bin/python -m pytest --cov=app --cov-report=term-missing -q
```

Other checks:

```bash
docker compose config -q                 # validate compose changes, from the repo root
bash -n installer/*.sh scripts/*.sh      # syntax-check shell
shellcheck installer/*.sh scripts/*.sh   # lint shell
```

Shell scripts have no unit tests: verify them with stub binaries on `PATH`
plus a functional run.

To run your local backend code instead of the published image, layer the dev
override on top of the main compose file:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

`docker-compose.dev.yml` builds `./backend` locally rather than pulling the
release image from GHCR. Cutting a release: [`docs/RELEASING.md`](docs/RELEASING.md).

If you change the database schema, add an Alembic revision (see
`backend/migrations/README.md`) together with the model change.

## End-to-end harness

`scripts/e2e-local.sh` exercises the real backend, Postgres and Traefik against
real Docker with a mock GitHub API. It needs at least 5 GB of free disk and
refuses to run next to real previews. See [docs/E2E.md](./docs/E2E.md).

## Commits and pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org/):
  `feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `ci:`, `chore:`, with an
  optional scope, for example `fix(policy): reject external networks`.
- Keep pull requests focused; describe what changed and why.
- Add or update tests for behavior changes.

PR checklist (also in the pull request template):

- [ ] Conventional Commit messages
- [ ] Backend tests pass with at least 95 % coverage
- [ ] `shellcheck` / `bash -n` clean for shell changes; `docker compose config -q` for compose changes
- [ ] Alembic revision for schema changes
- [ ] Docs and `CHANGELOG.md` updated for user-visible changes
- [ ] No secrets, personal data or private hostnames in the diff

## Historical design records

Earlier plans and validation notes live in [docs/history/](./docs/history/).
They are records, not current documentation.

## What and why

<!-- What does this change, and why? Link the issue it closes (Closes #123). -->

## How it was tested

<!-- Commands run, scenarios checked. -->

## Checklist

- [ ] Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/)
- [ ] Backend tests pass with the coverage gate (`cd backend && ../.venv-task/bin/python -m pytest --cov=app -q`, at least 95%)
- [ ] Shell changes pass `bash -n` and `shellcheck`; compose changes pass `docker compose config -q`
- [ ] Schema changes include an Alembic revision
- [ ] Docs and `CHANGELOG.md` updated where behavior changed
- [ ] No secrets, personal data or private hostnames in the diff
- [ ] Security-relevant change: I read `docs/SECURITY-MODEL.md` and did not loosen the compose privilege filter or the isolation rules

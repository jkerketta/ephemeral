# Phase 4 Manual E2E Validation — Compose Stacks

Manual end-to-end validation for Docker Compose support. Run this after
deploying Ephemeral (backend + Traefik) against a GitHub App installation.

## Prerequisites

- Ephemeral backend running with access to the Docker daemon
- Traefik listening on the `ephemeral-proxy` Docker network and serving
  `*.ephemeral.local` (or your configured `TRAEFIK_DOMAIN`) → replace the
  domain below if different
- The sample compose app pushed as a private repo:
  [`jkerketta/ephemeral-test-app`](https://github.com/jkerketta/ephemeral-test-app)
  (source of truth also lives in this repo under `testapp/`)
- The GitHub App is installed on the test-app repo

> **Naming:** compose projects are scoped per repository — PR numbers are
> only unique per repo. The project name is
> `ephemeral-pr-{n}-{sanitized-repo}` and previews are served at
> `pr-{n}-{sanitized-repo}.{domain}`. Compose files are detected in
> precedence order `compose.yaml` > `compose.yml` > `docker-compose.yml`
> and passed explicitly via `-f`.

## 1. Open a PR → build & bring-up

1. Clone `jkerketta/ephemeral-test-app`, create a branch, open a PR.
2. Ephemeral receives the `pull_request.opened` webhook and, because the repo
   contains a compose file (`compose.yaml` / `compose.yml` /
   `docker-compose.yml`):
   - clones the PR branch once,
   - runs
     `docker compose -p ephemeral-pr-{n}-{sanitized-repo} -f <file> up -d --build`,
   - recreates the container labelled `ephemeral.web=true` with per-PR
     Traefik labels on the `ephemeral-proxy` network (`attach_traefik`), keeping
     its original networks (so `db` DNS keeps resolving), Cmd, entrypoint,
     volumes, working dir and user,
   - sets `stack=true` on the `PreviewEnvironment` record,
   - posts the preview URL comment on the PR.

Verify:

```sh
PROJECT=ephemeral-pr-<n>-jkerkettaephemeral-test-app

# both containers exist under one project
docker compose -p $PROJECT ps

# web container carries preview + stack labels
docker inspect $PROJECT-web-1 \
  --format '{{json .Config.Labels}}' | jq

# web is attached to both the shared ephemeral-proxy network and the project net
docker inspect $PROJECT-web-1 --format '{{json .NetworkSettings.Networks}}' | jq 'keys'
```

## 2. Preview serves the app with working Postgres CRUD

Open `https://pr-<n>-jkerkettaephemeral-test-app.ephemeral.local` from the PR
comment (host includes the sanitized repo name):

- home page renders and lists todos (initially empty),
- add a todo via the form → it appears in the list (server action round-trip
  through Postgres),
- toggle it done → strikethrough persists across reload,

```sh
curl -s https://pr-<n>-jkerkettaephemeral-test-app.ephemeral.local/api/health   # {"status":"ok"}
curl -s https://pr-<n>-jkerkettaephemeral-test-app.ephemeral.local/api/todos    # JSON rows incl. your todo
```

Data survives page reloads but lives on tmpfs: it is throwaway by design.

## 3. Second push rebuilds

Push another commit to the same PR branch. Ephemeral receives
`synchronize`, tears the existing stack down, then rebuilds:

```sh
docker compose -p $PROJECT ps                   # new container IDs / image
```

The PR comment/status reflects the fresh environment; the preview URL is
unchanged.

## 4. Close PR → full teardown including volumes

Close the PR. Ephemeral runs
`docker compose -p ephemeral-pr-<n>-{sanitized-repo} down -v`
(volumes MUST go for stacks), removes the DB record, and leaves nothing behind:

```sh
# expect no output for all three
docker ps -a --filter "label=com.docker.compose.project=$PROJECT"
docker volume ls --format '{{.Name}}' | grep "$PROJECT"
docker network ls --format '{{.Name}}' | grep "ephemeral_pr" # compose nets removed
```

The shared `ephemeral-proxy` network itself must still exist (other previews /
Traefik depend on it). The web container must never be attached to
`ephemeral-control` — that network is for the backend and Postgres only.

## Regression guard: single-Dockerfile apps

Repeat steps 1–2 with any repo that has only a `Dockerfile` (no
`docker-compose.yml`). Behaviour must be unchanged: single-image build,
container start with Traefik labels, teardown via stop/remove.

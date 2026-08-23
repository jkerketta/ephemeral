# Phase 4 Manual E2E Validation — Compose Stacks

Manual end-to-end validation for Docker Compose support. Run this after
deploying Ephemeral (backend + Traefik) against a GitHub App installation.

## Prerequisites

- Ephemeral backend running with access to the Docker daemon
- Traefik listening on the `ephemeral` Docker network and serving
  `*.ephemeral.local` (or your configured `TRAefik_DOMAIN`) → replace the
  domain below if different
- The sample compose app pushed as a private repo:
  [`jkerketta/ephemeral-test-app`](https://github.com/jkerketta/ephemeral-test-app)
  (source of truth also lives in this repo under `testapp/`)
- The GitHub App is installed on the test-app repo

## 1. Open a PR → build & bring-up

1. Clone `jkerketta/ephemeral-test-app`, create a branch, open a PR.
2. Ephemeral receives the `pull_request.opened` webhook and, because the repo
   contains a `docker-compose.yml`:
   - clones the PR branch once,
   - runs `docker compose -p ephemeral-pr-{n} up -d --build`,
   - recreates the container labelled `ephemeral.web=true` with per-PR Traefik
     labels on the `ephemeral` network (`attach_traefik`),
   - sets `stack=true` on the `PreviewEnvironment` record,
   - posts the preview URL comment on the PR.

Verify:

```sh
# both containers exist under one project
docker compose -p ephemeral-pr-<n> ps

# web container carries preview + stack labels
docker inspect ephemeral-pr-<n>-web-1 \
  --format '{{json .Config.Labels}}' | jq
```

## 2. Preview serves the app with working Postgres CRUD

Open `https://pr-<n>.ephemeral.local` from the PR comment:

- home page renders and lists todos (initially empty),
- add a todo via the form → it appears in the list (server action round-trip
  through Postgres),
- toggle it done → strikethrough persists across reload,

```sh
curl -s https://pr-<n>.ephemeral.local/api/health   # {"status":"ok"}
curl -s https://pr-<n>.ephemeral.local/api/todos    # JSON rows incl. your todo
```

Data survives page reloads but lives on tmpfs: it is throwaway by design.

## 3. Second push rebuilds

Push another commit to the same PR branch. Ephemeral receives
`synchronize`, tears the existing stack down, then rebuilds:

```sh
docker compose -p ephemeral-pr-<n> ps        # new container IDs / image
```

The PR comment/status reflects the fresh environment; the preview URL is
unchanged.

## 4. Close PR → full teardown including volumes

Close the PR. Ephemeral runs `docker compose -p ephemeral-pr-<n> down -v`
(volumes MUST go for stacks), removes the DB record, and leaves nothing behind:

```sh
# expect no output for all three
docker ps -a --filter "label=com.docker.compose.project=ephemeral-pr-<n>"
docker volume ls --format '{{.Name}}' | grep "ephemeral-pr-<n>"
docker network ls --format '{{.Name}}' | grep "ephemeral_pr" # compose nets removed
```

The shared `ephemeral` network itself must still exist (other previews /
Traefik depend on it).

## Regression guard: single-Dockerfile apps

Repeat steps 1–2 with any repo that has only a `Dockerfile` (no
`docker-compose.yml`). Behaviour must be unchanged: single-image build,
container start with Traefik labels, teardown via stop/remove.

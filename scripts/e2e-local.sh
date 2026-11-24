#!/usr/bin/env bash
# Ephemeral local end-to-end harness (plan §3.3, task C6).
#
# Runs a fully isolated Ephemeral stack (compose project "ephemeral-e2e",
# Traefik on 127.0.0.1:${E2E_PORT:-8089}) against a mock GitHub API
# (scripts/mock-github.py) and a local `git daemon` serving a tiny fixture
# repo, then drives the public webhook contract and observes outcomes:
#
#   1. opened       -> preview serves HTTP 200, comment "Preview ready"
#   2. synchronize  -> same URL serves the new commit
#   3. broken push  -> comment "Preview failed", old content still served
#   4. closed       -> zero containers/volumes for e2e/app, "Preview removed"
#
# Everything it creates is removed on exit. See docs/E2E.md.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

E2E_PORT="${E2E_PORT:-8089}"
MIN_FREE_GB="${E2E_MIN_FREE_GB:-5}"
READY_TIMEOUT="${E2E_READY_TIMEOUT:-240}"
CLOSE_TIMEOUT="${E2E_CLOSE_TIMEOUT:-120}"
BACKEND_TIMEOUT="${E2E_BACKEND_TIMEOUT:-300}"
KEEP="${E2E_KEEP:-0}"
TRAEFIK_PLATFORM="${TRAEFIK_PLATFORM:-linux/amd64}"

PROJECT="ephemeral-e2e"
PROXY_NETWORK="ephemeral-proxy" # hardcoded in the backend (NETWORK_NAME)
CONTROL_NETWORK="ephemeral-e2e-control"
DOMAIN="e2e.localhost"
REPO_FULL="e2e/app"
PR=1
BACKEND_SERVICE="e2e-ephemeral"

TMP=""
COMPOSE_FILE=""
MOCK_PID=""
GIT_PID=""
CREATED_NETWORK=false
STACK_STARTED=false
declare -a RESULTS=()

log() { printf '==> %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

# --- cleanup --------------------------------------------------------------

remove_preview_resources() {
  local projects project
  projects="$(docker ps -a --filter "label=ephemeral.repo=${REPO_FULL}" \
    --format '{{.Label "com.docker.compose.project"}}' 2>/dev/null | sort -u)"
  for project in ${projects}; do
    [[ -n "${project}" ]] || continue
    (cd / && docker compose -p "${project}" down -v --rmi local --remove-orphans >/dev/null 2>&1) || true
  done
  docker ps -aq --filter "label=ephemeral.repo=${REPO_FULL}" | xargs -r docker rm -f >/dev/null 2>&1 || true
  docker volume ls -q --filter "label=ephemeral.repo=${REPO_FULL}" | xargs -r docker volume rm -f >/dev/null 2>&1 || true
  docker network ls -q --filter "label=ephemeral.repo=${REPO_FULL}" | xargs -r docker network rm >/dev/null 2>&1 || true
  # Preview images are named after the compose project: ephemeral-pr-<n>-<scope>-<service>.
  docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '^ephemeral-pr-[0-9]+-e2e-app-[0-9a-f]{6}' \
    | xargs -r docker rmi -f >/dev/null 2>&1 || true
}

cleanup() {
  local rc=$?
  set +e
  if [[ "${KEEP}" == "1" ]]; then
    warn "E2E_KEEP=1: leaving the stack, previews and ${TMP} in place."
    return "${rc}"
  fi
  log "Cleaning up"
  if [[ "${STACK_STARTED}" == true && -n "${COMPOSE_FILE}" ]]; then
    if [[ "${rc}" -ne 0 ]]; then
      docker compose -p "${PROJECT}" -f "${COMPOSE_FILE}" logs --tail=80 "${BACKEND_SERVICE}" 2>/dev/null \
        | sed 's/^/  backend| /' >&2
    fi
  fi
  remove_preview_resources
  if [[ -n "${COMPOSE_FILE}" && -f "${COMPOSE_FILE}" ]]; then
    docker compose -p "${PROJECT}" -f "${COMPOSE_FILE}" down -v --rmi local --remove-orphans >/dev/null 2>&1
  fi
  if [[ "${CREATED_NETWORK}" == true ]]; then
    docker network rm "${PROXY_NETWORK}" >/dev/null 2>&1
  fi
  [[ -n "${MOCK_PID}" ]] && kill "${MOCK_PID}" 2>/dev/null
  [[ -n "${GIT_PID}" ]] && kill "${GIT_PID}" 2>/dev/null
  wait 2>/dev/null
  [[ -n "${TMP}" && -d "${TMP}" ]] && rm -rf "${TMP}"
  return "${rc}"
}

# --- helpers --------------------------------------------------------------

free_gb() {
  df -Pk "$1" 2>/dev/null | awk 'NR==2 { printf "%d", $4 / 1048576 }'
}

check_disk() {
  local path gb min=""
  for path in "${TMPDIR:-/tmp}" /; do
    gb="$(free_gb "${path}")"
    [[ -n "${gb}" ]] || continue
    if [[ -z "${min}" || "${gb}" -lt "${min}" ]]; then min="${gb}"; fi
  done
  [[ -n "${min}" ]] || die "could not determine free disk space"
  if [[ "${min}" -lt "${MIN_FREE_GB}" ]]; then
    die "only ${min} GB free (< ${MIN_FREE_GB} GB); refusing to run the e2e harness"
  fi
  log "Disk check: ${min} GB free (>= ${MIN_FREE_GB} GB)"
}

free_port() {
  python3 -c 'import socket; s=socket.socket(); s.bind(("0.0.0.0", 0)); print(s.getsockname()[1]); s.close()'
}

require_tools() {
  local tool
  for tool in docker git python3 curl openssl; do
    command -v "${tool}" >/dev/null 2>&1 || die "${tool} is required"
  done
  docker info >/dev/null 2>&1 || die "Docker daemon is not reachable"
  docker compose version >/dev/null 2>&1 || die "docker compose v2 is required"
  git daemon -h >/dev/null 2>&1 || [[ $? -eq 129 ]] || die "git daemon is required"
}

refuse_foreign_previews() {
  # The e2e backend shares this Docker daemon: refuse to run next to real
  # previews (a reconciler or image sweep must never see them).
  local foreign
  foreign="$(docker ps -a --filter label=ephemeral.managed=true --format '{{.Label "ephemeral.repo"}}' \
    | grep -v -x -F "${REPO_FULL}" || true)"
  if [[ -n "${foreign}" && "${E2E_ALLOW_SHARED_DAEMON:-0}" != "1" ]]; then
    die "this Docker daemon runs real previews (${foreign//$'\n'/, }); set E2E_ALLOW_SHARED_DAEMON=1 to run anyway"
  fi
}

wait_for_file() {
  local file="$1" deadline=$((SECONDS + 20))
  while [[ ! -s "${file}" ]]; do
    ((SECONDS < deadline)) || return 1
    sleep 0.2
  done
}

git_fixture() {
  git -C "${TMP}/work" -c user.name=e2e -c user.email=e2e@example.invalid -c commit.gpgsign=false "$@"
}

commit_fixture() {
  # commit_fixture <message> -> prints the new SHA and updates refs/pull/1/head.
  git_fixture add -A >/dev/null
  git_fixture commit -q -m "$1" >/dev/null
  git_fixture push -q --force "${TMP}/git/e2e/app.git" "HEAD:refs/heads/feature" "HEAD:refs/pull/${PR}/head" >/dev/null
  git_fixture rev-parse HEAD
}

write_app() {
  # write_app <version> [broken]
  cat >"${TMP}/work/index.html" <<EOF
<!doctype html><title>e2e</title><p>ephemeral e2e version $1</p>
EOF
  if [[ "${2:-}" == broken ]]; then
    cat >"${TMP}/work/Dockerfile" <<'EOF'
FROM python:3.12-alpine
RUN echo "intentionally broken e2e build" && exit 1
EOF
  else
    cat >"${TMP}/work/Dockerfile" <<'EOF'
FROM python:3.12-alpine
WORKDIR /srv
COPY index.html .
ENV PORT=3000
CMD ["sh", "-c", "exec python -m http.server \"$PORT\""]
EOF
  fi
}

set_mock_head() {
  printf '{"pulls": {"%s#%s": {"sha": "%s", "ref": "feature", "state": "%s"}}}\n' \
    "${REPO_FULL}" "${PR}" "$1" "${2:-open}" >"${TMP}/state.json.tmp"
  mv "${TMP}/state.json.tmp" "${TMP}/state.json"
}

send_webhook() {
  # send_webhook <action> <sha> -> HTTP status on stdout
  python3 "${TMP}/send_webhook.py" "$1" "$2"
}

preview_get() {
  curl -s -m 5 -H "Host: ${PREVIEW_HOST}" "http://127.0.0.1:${E2E_PORT}/" 2>/dev/null || true
}

preview_status() {
  curl -s -o /dev/null -m 5 -w '%{http_code}' -H "Host: ${PREVIEW_HOST}" "http://127.0.0.1:${E2E_PORT}/" 2>/dev/null || true
}

mock_comment_has() {
  # mock_comment_has <substring>... : any comment POST/PATCH whose body has all substrings
  python3 - "${TMP}/requests.jsonl" "$@" <<'EOF'
import json, re, sys
log, needles = sys.argv[1], sys.argv[2:]
pat = re.compile(r"/repos/[^/]+/[^/]+/issues/(\d+/comments|comments/\d+)$")
try:
    lines = open(log, encoding="utf-8").read().splitlines()
except FileNotFoundError:
    sys.exit(1)
for line in lines:
    entry = json.loads(line)
    if entry["method"] in ("POST", "PATCH") and pat.search(entry["path"]):
        body = (entry.get("body") or {}).get("body", "")
        if all(n in body for n in needles):
            sys.exit(0)
sys.exit(1)
EOF
}

served_sha_label() {
  docker ps --filter "label=ephemeral.repo=${REPO_FULL}" --filter "label=ephemeral.preview=true" \
    --format '{{.Label "ephemeral.sha"}}' | head -n1
}

wait_until() {
  # wait_until <timeout-seconds> <command...>
  local timeout="$1" deadline
  shift
  deadline=$((SECONDS + timeout))
  until "$@"; do
    ((SECONDS < deadline)) || return 1
    sleep 3
  done
}

record() {
  RESULTS+=("$1|$2|$3")
  printf '%s %s: %s\n' "$([[ "$2" == PASS ]] && echo '[PASS]' || echo '[FAIL]')" "$1" "$3"
}

# --- setup ----------------------------------------------------------------

setup_tmp() {
  TMP="$(mktemp -d "${TMPDIR:-/tmp}/ephemeral-e2e.XXXXXX")"
  mkdir -p "${TMP}/git/e2e" "${TMP}/work"
  openssl genrsa -out "${TMP}/app-key.pem" 2048 >/dev/null 2>&1 || true
  [[ -s "${TMP}/app-key.pem" ]] || die "could not generate the throwaway App key with openssl"
  chmod 644 "${TMP}/app-key.pem" # read by the backend container (throwaway key)
  WEBHOOK_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  : >"${TMP}/requests.jsonl"
}

setup_git() {
  git init -q --bare "${TMP}/git/e2e/app.git"
  git init -q "${TMP}/work"
  write_app 1
  SHA1="$(commit_fixture "e2e v1")"
  GIT_PORT="$(free_port)"
  git daemon --export-all --reuseaddr --base-path="${TMP}/git" --port="${GIT_PORT}" \
    --pid-file="${TMP}/git-daemon.pid" "${TMP}/git" >"${TMP}/git-daemon.log" 2>&1 &
  GIT_PID=$!
  log "git daemon on :${GIT_PORT} (pid ${GIT_PID})"
}

setup_mock() {
  set_mock_head "${SHA1}"
  python3 "${SCRIPT_DIR}/mock-github.py" --port 0 --log "${TMP}/requests.jsonl" \
    --state "${TMP}/state.json" --port-file "${TMP}/mock.port" >"${TMP}/mock.log" 2>&1 &
  MOCK_PID=$!
  wait_for_file "${TMP}/mock.port" || die "mock-github did not start (see ${TMP}/mock.log)"
  MOCK_PORT="$(tr -d '[:space:]' <"${TMP}/mock.port")"
  log "mock GitHub on :${MOCK_PORT} (pid ${MOCK_PID})"
}

write_webhook_sender() {
  cat >"${TMP}/send_webhook.py" <<EOF
import hashlib, hmac, json, sys, urllib.error, urllib.request, uuid
action, sha = sys.argv[1], sys.argv[2]
repo = {"full_name": "${REPO_FULL}", "name": "app", "owner": {"login": "e2e"}}
state = "closed" if action == "closed" else "open"
payload = {
    "action": action,
    "number": ${PR},
    "pull_request": {
        "number": ${PR}, "state": state, "draft": False, "merged": False, "labels": [],
        "head": {"ref": "feature", "sha": sha, "repo": {"full_name": "${REPO_FULL}"}},
        "base": {"ref": "main", "repo": {"full_name": "${REPO_FULL}"}},
    },
    "repository": repo,
    "installation": {"id": 1},
    "sender": {"login": "e2e-bot"},
}
body = json.dumps(payload).encode()
sig = "sha256=" + hmac.new(b"${WEBHOOK_SECRET}", body, hashlib.sha256).hexdigest()
req = urllib.request.Request(
    "http://127.0.0.1:${E2E_PORT}/webhook", data=body, method="POST",
    headers={
        "Host": "${DOMAIN}", "Content-Type": "application/json",
        "X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid.uuid4()),
        "X-Hub-Signature-256": sig,
    },
)
try:
    with urllib.request.urlopen(req, timeout=30) as resp:
        print(resp.status)
except urllib.error.HTTPError as exc:
    print(exc.code)
EOF
}

write_compose() {
  COMPOSE_FILE="${TMP}/docker-compose.e2e.yml"
  cat >"${COMPOSE_FILE}" <<EOF
name: ${PROJECT}
services:
  e2e-traefik:
    image: traefik:v3.7.13
    platform: ${TRAEFIK_PLATFORM}
    container_name: ${PROJECT}-traefik
    security_opt: ["no-new-privileges:true"]
    command:
      - "--log.level=INFO"
      - "--entrypoints.web.address=:80"
      - "--providers.docker=true"
      - "--providers.docker.endpoint=unix:///var/run/docker.sock"
      - "--providers.docker.exposedbydefault=false"
      - "--providers.docker.network=${PROXY_NETWORK}"
      # Only route the e2e backend and e2e previews, never a co-hosted stack.
      - "--providers.docker.constraints=Label(\`ephemeral.e2e\`,\`true\`) || Label(\`ephemeral.repo\`,\`${REPO_FULL}\`)"
    ports: ["127.0.0.1:${E2E_PORT}:80"]
    volumes: ["/var/run/docker.sock:/var/run/docker.sock:ro"]
    networks: [proxy]

  ${BACKEND_SERVICE}:
    build: ${REPO_DIR}/backend
    container_name: ${PROJECT}-backend
    environment:
      DATABASE_URL: postgresql+asyncpg://ephemeral:ephemeral@e2e-db:5432/ephemeral
      GITHUB_APP_ID: "1"
      GITHUB_APP_CLIENT_ID: Iv1.e2e
      GITHUB_APP_PRIVATE_KEY_PATH: /app/secrets/github-app.pem
      GITHUB_WEBHOOK_SECRET: "${WEBHOOK_SECRET}"
      GITHUB_API_BASE_URL: http://host.docker.internal:${MOCK_PORT}
      GITHUB_GIT_BASE_URL: git://host.docker.internal:${GIT_PORT}
      TRAEFIK_DOMAIN: ${DOMAIN}
      TRAEFIK_INTERNAL_URL: http://e2e-traefik:80
      EPHEMERAL_INGRESS: local
      EPHEMERAL_ALLOWED_OWNERS: ""
      EPHEMERAL_ALLOWED_REPOS: ""
      EPHEMERAL_FORK_PRS: allow
      EPHEMERAL_MIN_FREE_GB: "1"
      EPHEMERAL_IMAGE_RETENTION_DAYS: "36500"
      EPHEMERAL_PREVIEW_READY_TIMEOUT: "120"
      EPHEMERAL_WORKER_POLL_INTERVAL: "0.5"
      DEFAULT_PORT: "3000"
    extra_hosts: ["host.docker.internal:host-gateway"]
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ${TMP}/app-key.pem:/app/secrets/github-app.pem:ro
    depends_on:
      e2e-db:
        condition: service_healthy
    networks: [proxy, control]
    labels:
      ephemeral.e2e: "true"
      traefik.enable: "true"
      traefik.http.routers.ephemeral-e2e.rule: Host(\`${DOMAIN}\`)
      traefik.http.routers.ephemeral-e2e.entrypoints: web
      traefik.http.routers.ephemeral-e2e.service: ephemeral-e2e
      traefik.http.services.ephemeral-e2e.loadbalancer.server.port: "8000"

  e2e-db:
    image: postgres:16-alpine
    container_name: ${PROJECT}-db
    environment:
      POSTGRES_USER: ephemeral
      POSTGRES_PASSWORD: ephemeral
      POSTGRES_DB: ephemeral
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ephemeral -d ephemeral"]
      interval: 2s
      timeout: 5s
      retries: 30
    networks: [control]

networks:
  proxy:
    name: ${PROXY_NETWORK}
    external: true
  control:
    name: ${CONTROL_NETWORK}
    internal: true
EOF
}

start_stack() {
  if ! docker network inspect "${PROXY_NETWORK}" >/dev/null 2>&1; then
    docker network create "${PROXY_NETWORK}" >/dev/null
    CREATED_NETWORK=true
    log "Created network ${PROXY_NETWORK} (removed again on exit)"
  fi
  # A previous aborted run may have left the project behind.
  docker compose -p "${PROJECT}" -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
  remove_preview_resources
  log "Building and starting the e2e stack (project ${PROJECT}, port ${E2E_PORT})"
  STACK_STARTED=true
  docker compose -p "${PROJECT}" -f "${COMPOSE_FILE}" up -d --build --quiet-pull
  log "Waiting for the backend through Traefik"
  wait_until "${BACKEND_TIMEOUT}" backend_healthy || die "backend did not become healthy within ${BACKEND_TIMEOUT}s"
  PREVIEW_HOST="$(docker compose -p "${PROJECT}" -f "${COMPOSE_FILE}" exec -T "${BACKEND_SERVICE}" python -c \
    "from app.services.github import preview_scope; from app.services.docker import preview_hostname; print(preview_hostname(${PR}, '${DOMAIN}', preview_scope('${REPO_FULL}')))" \
    | tr -d '[:space:]')"
  [[ -n "${PREVIEW_HOST}" ]] || die "could not compute the preview hostname"
  log "Preview host: ${PREVIEW_HOST}"
}

backend_healthy() {
  [[ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' -H "Host: ${DOMAIN}" "http://127.0.0.1:${E2E_PORT}/health" || true)" == 200 ]]
}

# --- scenarios ------------------------------------------------------------

serves() { [[ "$(preview_status)" == 200 ]] && preview_get | grep -q "version $1"; }

scenario_open() {
  local code
  code="$(send_webhook opened "${SHA1}")"
  [[ "${code}" == 202 ]] || { echo "webhook returned ${code}, expected 202"; return 1; }
  wait_until "${READY_TIMEOUT}" serves 1 || { echo "preview never served version 1 (HTTP $(preview_status))"; return 1; }
  wait_until 30 mock_comment_has "Preview ready" "${SHA1:0:7}" || { echo "no 'Preview ready' comment"; return 1; }
  echo "HTTP 200 at ${PREVIEW_HOST}, ready comment for ${SHA1:0:7}"
}

scenario_push() {
  local code
  write_app 2
  SHA2="$(commit_fixture "e2e v2")"
  set_mock_head "${SHA2}"
  code="$(send_webhook synchronize "${SHA2}")"
  [[ "${code}" == 202 ]] || { echo "webhook returned ${code}, expected 202"; return 1; }
  wait_until "${READY_TIMEOUT}" serves 2 || { echo "preview never served version 2"; return 1; }
  wait_until 30 mock_comment_has "Preview ready" "${SHA2:0:7}" || { echo "no ready comment for ${SHA2:0:7}"; return 1; }
  local label
  label="$(served_sha_label)"
  [[ -z "${label}" || "${label}" == "${SHA2}" ]] || { echo "container ephemeral.sha=${label}, expected ${SHA2}"; return 1; }
  echo "same URL now serves ${SHA2:0:7}"
}

scenario_broken() {
  local code
  write_app 3 broken
  SHA3="$(commit_fixture "e2e broken")"
  set_mock_head "${SHA3}"
  code="$(send_webhook synchronize "${SHA3}")"
  [[ "${code}" == 202 ]] || { echo "webhook returned ${code}, expected 202"; return 1; }
  wait_until "${READY_TIMEOUT}" mock_comment_has "Preview failed" "${SHA3:0:7}" \
    || { echo "no 'Preview failed' comment for ${SHA3:0:7}"; return 1; }
  serves 2 || { echo "old preview (version 2) no longer served after the failed build"; return 1; }
  echo "failure reported, version 2 still served"
}

no_leftovers() {
  [[ -z "$(docker ps -aq --filter label=ephemeral.managed=true --filter "label=ephemeral.repo=${REPO_FULL}")" ]] \
    && [[ -z "$(docker volume ls -q --filter label=ephemeral.managed=true --filter "label=ephemeral.repo=${REPO_FULL}")" ]]
}

scenario_close() {
  local code
  set_mock_head "${SHA3:-${SHA1}}" closed
  code="$(send_webhook closed "${SHA3:-${SHA1}}")"
  [[ "${code}" == 202 ]] || { echo "webhook returned ${code}, expected 202"; return 1; }
  wait_until "${CLOSE_TIMEOUT}" no_leftovers || {
    echo "leftovers after ${CLOSE_TIMEOUT}s: $(docker ps -a --filter "label=ephemeral.repo=${REPO_FULL}" --format '{{.Names}}' | tr '\n' ' ')"
    return 1
  }
  wait_until 30 mock_comment_has "Preview removed" || { echo "no 'Preview removed' comment"; return 1; }
  echo "zero containers/volumes for ${REPO_FULL}, removal comment posted"
}

run_scenario() {
  local name="$1" fn="$2" out
  log "Scenario: ${name}"
  if out="$("${fn}" 2>&1)"; then
    record "${name}" PASS "${out##*$'\n'}"
  else
    record "${name}" FAIL "${out//$'\n'/ | }"
  fi
}

# Scenario functions run in a subshell (command substitution), so state
# they create (new SHAs) is recomputed here from the fixture repo.
refresh_shas() {
  local head
  head="$(git_fixture rev-parse HEAD)"
  case "$1" in
    push) SHA2="${head}" ;;
    broken) SHA3="${head}" ;;
  esac
}

main() {
  require_tools
  check_disk
  refuse_foreign_previews
  trap cleanup EXIT
  setup_tmp
  setup_git
  setup_mock
  write_webhook_sender
  write_compose
  start_stack

  run_scenario "1 open -> ready" scenario_open
  run_scenario "2 push -> new content" scenario_push
  refresh_shas push
  run_scenario "3 broken push -> failed, old kept" scenario_broken
  refresh_shas broken
  run_scenario "4 close -> zero leftovers" scenario_close

  echo
  echo "E2E summary"
  local entry failed=0 name status
  for entry in "${RESULTS[@]}"; do
    IFS='|' read -r name status _ <<<"${entry}"
    printf '  %-40s %s\n' "${name}" "${status}"
    [[ "${status}" == PASS ]] || failed=1
  done
  if [[ "${failed}" -ne 0 ]]; then
    echo "E2E: FAIL"
    return 1
  fi
  echo "E2E: PASS"
}

main "$@"

#!/usr/bin/env bash
# Ephemeral live-host smoke check.
#
# Run ON THE HOST, after `ephemeral start`, to verify every stack property
# that does not require a real GitHub round-trip. Complements
# docs/OPERATOR-RUNBOOK.md (Step 1.3).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${EPHEMERAL_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
COMPOSE_FILE="${REPO_DIR}/docker-compose.yml"
ENV_FILE="${REPO_DIR}/.env"

WITH_PREVIEW=false
JSON_MODE=false

usage() {
  cat <<'EOF'
Ephemeral live-host smoke check

Usage: scripts/smoke-check.sh [--with-preview] [--json]

Options:
  --with-preview  Seed a fake preview container (image traefik/whoami) with
                  Traefik labels, verify routing, then verify its removal.
  --json          Emit one JSON array of {check,status,detail} objects.
  -h, --help      Show this help.

Environment overrides:
  EPHEMERAL_DIR   Checkout containing docker-compose.yml (default: parent of
                  this script).
EOF
}

for arg in "$@"; do
  case "${arg}" in
    --with-preview) WITH_PREVIEW=true ;;
    --json) JSON_MODE=true ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "unknown argument: ${arg} (try --help)" >&2
      exit 2
      ;;
  esac
done

if [[ ! -f "${COMPOSE_FILE}" ]]; then
  echo "docker-compose.yml not found at ${COMPOSE_FILE}; set EPHEMERAL_DIR or run from a checkout" >&2
  exit 2
fi

# shellcheck disable=SC2329
compose() {
  docker compose -f "${COMPOSE_FILE}" "$@"
}

read_traefik_domain() {
  if [[ -f "${ENV_FILE}" ]]; then
    awk -F= '$1 ~ "^#" {next} $1 == "TRAEFIK_DOMAIN" {sub(/^[^=]*=/, "", $0); print; exit}' "${ENV_FILE}"
  fi
}

DOMAIN="$(read_traefik_domain)"
DOMAIN="${DOMAIN:-ephemeral.local}"
FAKE_HOST="smoke-fake-preview.${DOMAIN}"
FAKE_CONTAINER="ephemeral-smoke-fake-preview"
FAKE_SEEDED=false

RESULTS=()

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/}"
  s="${s//$'\t'/ }"
  printf '%s' "${s}"
}

record() {
  # record <status> <check> <detail>
  RESULTS+=("{\"check\":\"$(json_escape "$2")\",\"status\":\"$1\",\"detail\":\"$(json_escape "$3")\"}")
}

# Human-readable progress goes to stdout normally; in --json mode it moves to
# stderr so stdout carries only the machine-readable array.
emit() {
  if [[ "${JSON_MODE}" == true ]]; then
    printf '%s\n' "$1" >&2
  else
    printf '%s\n' "$1"
  fi
}

pass() {
  record "PASS" "$1" "${2:-}"
  emit "PASS $1${2:+ — ${2}}"
}

fail() {
  record "FAIL" "$1" "${2:-}"
  printf 'FAIL %s%s\n' "$1" "${2:+ — ${2}}" >&2
}

finish() {
  # finish <ok>
  if [[ "${JSON_MODE}" == true ]]; then
    local item out="[" first=true
    if [[ "${#RESULTS[@]}" -gt 0 ]]; then
      for item in "${RESULTS[@]}"; do
        if [[ "${first}" == true ]]; then first=false; else out+=","; fi
        out+="${item}"
      done
    fi
    printf '%s\n' "${out}]"
  fi
  if [[ "$1" == false ]]; then
    exit 1
  fi
  exit 0
}

run_check() {
  # run_check <name> <command...> — fail-fast wrapper.
  local name="$1"
  shift
  local detail=""
  if detail="$("$@" 2>&1)"; then
    pass "${name}" "${detail}"
  else
    [[ -z "${detail}" ]] && detail="command failed: $*"
    fail "${name}" "${detail}"
    finish false
  fi
}

# --- check_host_disk_free -----------------------------------------------------
# At least 10 GB free where Docker stores data (the dev host ran out of disk).
# shellcheck disable=SC2329
check_host_disk_free() {
  local path="/" free_kb
  [[ "$(uname -s)" == "Darwin" ]] && path="${HOME}"
  free_kb="$(df -Pk "${path}" | awk 'NR==2 {print $4}')"
  if [[ -z "${free_kb}" ]]; then
    printf 'could not determine free disk space for %s' "${path}"
    return 1
  fi
  if [[ "${free_kb}" -lt 10485760 ]]; then
    printf 'only %d MB free on %s (need >= 10 GB)' "$((free_kb / 1024))" "${path}"
    return 1
  fi
  printf '%d GB free on %s' "$((free_kb / 1024 / 1024))" "${path}"
}

# --- check_stack_up -----------------------------------------------------------
# All three stack services exist and are running.
# shellcheck disable=SC2329
check_stack_up() {
  local ps_output missing="" absent="traefik ephemeral db" svc state
  if ! ps_output="$(compose ps --format '{{.Service}} {{.State}}' 2>/dev/null)"; then
    printf 'could not query stack state (is the Docker daemon running?)'
    return 1
  fi
  while read -r svc state; do
    case "${svc}" in
      traefik|ephemeral|db)
        absent="${absent/${svc}/}"
        [[ "${state}" == "running"* ]] || missing+="${svc}(state=${state}) "
        ;;
    esac
  done <<< "${ps_output}"
  missing+="$(printf '%s' "${absent}" | tr -s ' ' | sed 's/^ //')"
  if [[ -z "$(printf '%s' "${missing}" | tr -d ' ')" ]]; then
    printf 'traefik, ephemeral, db all running'
  else
    printf 'not running or missing: %s' "${missing}"
    return 1
  fi
}

# --- check_backend_health -----------------------------------------------------
# Backend /health through Traefik using the configured Host header.
# shellcheck disable=SC2329
check_backend_health() {
  local body
  if ! body="$(curl -fsS --max-time 10 -H "Host: ${DOMAIN}" http://127.0.0.1/health)"; then
    printf 'GET http://127.0.0.1/health (Host: %s) failed; is Traefik listening on :80?' "${DOMAIN}"
    return 1
  fi
  case "${body}" in
    *'"status":"ok"'*) printf '%s' "${body}" ;;
    *) printf 'unexpected body: %s' "${body}"; return 1 ;;
  esac
}

# --- check_docker_from_backend ------------------------------------------------
# Docker daemon reachable from inside the backend container.
# shellcheck disable=SC2329
check_docker_from_backend() {
  local version
  if ! version="$(compose exec -T ephemeral docker version --format '{{.Server.Version}}')"; then
    printf 'docker not usable inside ephemeral container; backend needs the socket mounted and the docker CLI installed (see OPERATOR-RUNBOOK.md Step 1.3)'
    return 1
  fi
  printf 'daemon version %s visible from backend' "${version}"
}

# --- check_db_reachable -------------------------------------------------------
# Postgres reachable from the backend container over the compose network,
# with the backend's own DATABASE_URL (the installer generates a password).
# shellcheck disable=SC2329
check_db_reachable() {
  if ! compose exec -T ephemeral python -c "import asyncio, asyncpg, os
async def main():
    url = os.environ['DATABASE_URL'].replace('postgresql+asyncpg://', 'postgresql://', 1)
    conn = await asyncio.wait_for(asyncpg.connect(url), 10)
    await conn.close()
asyncio.run(main())"; then
    printf 'backend cannot connect to postgres at db:5432'
    return 1
  fi
  printf 'postgres reachable from backend at db:5432'
}

# --- check_preview_table ------------------------------------------------------
# preview_environments table exists and is queryable.
# shellcheck disable=SC2329
check_preview_table() {
  local out
  if ! out="$(compose exec -T ephemeral python -c "import asyncio, asyncpg, os
async def main():
    url = os.environ['DATABASE_URL'].replace('postgresql+asyncpg://', 'postgresql://', 1)
    conn = await asyncio.wait_for(asyncpg.connect(url), 10)
    n = await conn.fetchval('SELECT count(*) FROM preview_environments')
    print('rows=' + str(n))
    await conn.close()
asyncio.run(main())")"; then
    printf 'SELECT count(*) FROM preview_environments failed; migrations did not run?'
    return 1
  fi
  printf 'preview_environments queryable (%s)' "${out}"
}

# --- check_traefik_api --------------------------------------------------------
# Traefik API responds. :8080 is no longer published by the stack, so this
# tries it only for operators who re-published it, then the api@internal
# router via the web entrypoint. Prints the endpoint that worked.
# shellcheck disable=SC2329
check_traefik_api() {
  local body
  if body="$(curl -fsS --max-time 5 http://127.0.0.1:8080/api/version 2>/dev/null)"; then
    printf 'insecure :8080 %s' "${body}"
    return 0
  fi
  if body="$(curl -fsS --max-time 5 -H "Host: ${DOMAIN}" http://127.0.0.1/api/version 2>/dev/null)"; then
    printf 'api@internal routed %s' "${body}"
    return 0
  fi
  # The default stack exposes no API (no :8080 publish, no api@internal
  # router); that is a supported configuration, so note it rather than fail.
  printf 'Traefik API not exposed (optional; add an api@internal router label, OPERATOR-RUNBOOK Step 1.3)'
  return 0
}

# --- seeded fake preview (--with-preview) -------------------------------------
seed_fake_preview() {
  if docker run -d --name "${FAKE_CONTAINER}" \
    --label ephemeral.preview=true \
    --label traefik.enable=true \
    --label "traefik.http.routers.smoke-fake.rule=Host(\`${FAKE_HOST}\`)" \
    --label 'traefik.http.routers.smoke-fake.entrypoints=web' \
    --label 'traefik.http.routers.smoke-fake.service=smoke-fake' \
    --label 'traefik.http.services.smoke-fake.loadbalancer.server.port=80' \
    --network ephemeral-proxy \
    traefik/whoami >/dev/null; then
    FAKE_SEEDED=true
  else
    return 1
  fi
}

# shellcheck disable=SC2329
cleanup_fake_preview() {
  docker rm -f "${FAKE_CONTAINER}" >/dev/null 2>&1 || true
}

# Interrupted runs must not leak the seeded fake preview: the trap fires
# on EXIT/INT/TERM and is a no-op until a seed actually succeeded.
# shellcheck disable=SC2329
cleanup_if_seeded() {
  if [[ "${FAKE_SEEDED}" == true ]]; then
    cleanup_fake_preview
  fi
}
trap cleanup_if_seeded EXIT INT TERM

# shellcheck disable=SC2329
check_seeded_routing() {
  local attempt=1 body=""
  while [[ "${attempt}" -le 10 ]]; do
    if body="$(curl -fsS --max-time 5 -H "Host: ${FAKE_HOST}" http://127.0.0.1/ 2>/dev/null)"; then
      break
    fi
    sleep 1
    attempt=$((attempt + 1))
  done
  case "${body}" in
    *"Hostname:"*) printf 'whoami answered for Host %s' "${FAKE_HOST}" ;;
    *)
      # Cleanup is handled by the EXIT/INT/TERM trap.
      printf 'no response for Host %s within 10s' "${FAKE_HOST}"
      return 1
      ;;
  esac
}

# shellcheck disable=SC2329
check_routers_count() {
  local body=""
  if ! body="$(curl -fsS --max-time 5 http://127.0.0.1:8080/api/http/routers 2>/dev/null ||
               curl -fsS --max-time 5 -H "Host: ${DOMAIN}" http://127.0.0.1/api/http/routers 2>/dev/null)"; then
    printf 'Traefik API routers endpoint unreachable'
    return 1
  fi
  case "${body}" in
    *'"smoke-fake"'*) printf 'router smoke-fake registered (routers > 0)' ;;
    *)
      printf 'router smoke-fake absent from Traefik API'
      return 1
      ;;
  esac
}

# shellcheck disable=SC2329
check_seeded_cleanup() {
  cleanup_fake_preview
  if [[ -z "$(docker ps -aq --filter "name=${FAKE_CONTAINER}")" ]]; then
    printf '%s removed' "${FAKE_CONTAINER}"
  else
    printf '%s could not be removed' "${FAKE_CONTAINER}"
    return 1
  fi
}

# --- check_leftover_scan ------------------------------------------------------
# Zero leftovers when no preview should be active. Scans, per its contract:
# containers labelled ephemeral.preview=true AND anything named
# ephemeral-pr-* (covers compose sidecars like a stack's db, which carry no
# preview label), ephemeral-pr-* compose volumes, and ephemeral-preview*
# images. The fake preview container is NOT excluded — if it leaks, this
# check must say so.
# shellcheck disable=SC2329
check_leftover_scan() {
  local leftovers=0 name
  while read -r name; do
    [[ -n "${name}" ]] && leftovers=$((leftovers + 1))
  done < <(docker ps -a --filter 'label=ephemeral.preview=true' --format '{{.Names}}')
  while read -r name; do
    [[ -n "${name}" ]] && leftovers=$((leftovers + 1))
  done < <(docker ps -a --filter 'name=ephemeral-pr-' --format '{{.Names}}')
  while read -r name; do
    [[ -n "${name}" ]] && leftovers=$((leftovers + 1))
  done < <(docker volume ls -q | grep '^ephemeral-pr-' || true)
  while read -r name; do
    [[ -n "${name}" ]] && leftovers=$((leftovers + 1))
  done < <(docker images --format '{{.Repository}}:{{.Tag}}' | grep '^ephemeral-preview' || true)
  if [[ "${leftovers}" -eq 0 ]]; then
    printf 'zero preview containers/volumes/images remaining'
  else
    printf '%d leftover artifact(s): preview-labelled or ephemeral-pr-* named containers, ephemeral-pr-* volumes or ephemeral-preview* images' "${leftovers}"
    return 1
  fi
}

main() {
  run_check "host-disk-free" check_host_disk_free
  run_check "stack-up-running" check_stack_up
  run_check "backend-health-via-traefik" check_backend_health
  run_check "docker-daemon-from-backend" check_docker_from_backend
  run_check "db-reachable-from-backend" check_db_reachable
  run_check "preview-environments-table-queryable" check_preview_table
  run_check "traefik-api-responds" check_traefik_api

  if [[ "${WITH_PREVIEW}" == true ]]; then
    if seed_fake_preview; then
      run_check "seeded-preview-routing" check_seeded_routing
      run_check "traefik-api-routers-count" check_routers_count
      run_check "seeded-preview-cleanup" check_seeded_cleanup
    else
      fail "seeded-preview-routing" "could not start ${FAKE_CONTAINER} (is image traefik/whoami pullable?)"
      finish false
    fi
  fi

  run_check "leftover-resource-scan" check_leftover_scan
  finish true
}

main

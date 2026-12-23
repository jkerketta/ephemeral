#!/usr/bin/env bash
# Ephemeral local end-to-end harness (plan §3.3, task C6; PRD W2.1/W2.2).
#
# Runs a fully isolated Ephemeral stack (compose project "ephemeral-e2e",
# Traefik on 127.0.0.1:${E2E_PORT:-8089}, its own egress guard) against a
# mock GitHub API (scripts/mock-github.py) and a local `git daemon` serving
# a tiny fixture repo, then drives the public webhook contract and observes
# outcomes:
#
#   1. opened       -> preview serves HTTP 200, comment "Preview ready"
#   2. synchronize  -> same URL serves the new commit
#   3. broken push  -> comment "Preview failed", old content still served
#  3b. label hijack -> a Dockerfile LABEL traefik router is refused by the
#                      label policy before any container changes (H1)
#  3c. image hijack -> `image: <backend image>` on a built service is
#                      refused; the backend image ID is unchanged (C1)
#   4. guard        -> /health egress_guard=active, guard container healthy
#   5. build egress -> a Dockerfile RUN step cannot reach host/LAN/metadata,
#                      can reach the internet, public ADD works (W2.2, H3)
#  5b. build ADD    -> builder-side ADD from the host IP / docker0 gateway
#                      never reaches the listener; the isolated builder sits
#                      on ephemeral-build (ephbuild0) (H3)
#   6. run egress   -> same from inside the running preview (W2.2 runtime)
#   7. cross-PR     -> preview 1 cannot reach preview 2; both serve (W2.1)
#   8. guard purge  -> rules survive a guard stop; purge makes check fail;
#                      a restart restores them
#   9. closed       -> zero containers/volumes for e2e/app, "Preview removed"
#
# Scenarios 5-7 need a Linux host (E2E_ISOLATION=auto skips them elsewhere).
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
ISOLATION="${E2E_ISOLATION:-auto}"
LISTEN_PORT="${E2E_LISTEN_PORT:-18080}"
PUBLIC_URL="${E2E_PUBLIC_URL:-https://example.com}"
PROBE_TIMEOUT="${E2E_PROBE_TIMEOUT:-3}"

PROJECT="ephemeral-e2e"
PROXY_NETWORK="ephemeral-proxy" # hardcoded in the backend (NETWORK_NAME)
CONTROL_NETWORK="ephemeral-e2e-control"
DOMAIN="e2e.localhost"
REPO_FULL="e2e/app"
PR=1
PR2=2
BACKEND_SERVICE="e2e-ephemeral"
BACKEND_CONTAINER="${PROJECT}-backend"
GUARD_SERVICE="e2e-egress-guard"
GUARD_CONTAINER="${PROJECT}-egress-guard"
PROD_GUARD_CONTAINER="ephemeral-egress-guard"
E2E_IMAGE="ephemeral-e2e-backend:local"
METADATA_IP="169.254.169.254"
BUILD_NETWORK="ephemeral-build" # hardcoded in the backend (isolated builders)
ADD_NONCE=""
CREATED_BUILD_NETWORK=false

TMP=""
COMPOSE_FILE=""
MOCK_PID=""
GIT_PID=""
LISTENER_PID=""
CREATED_NETWORK=false
STACK_STARTED=false
PURGE_GUARD_ON_EXIT=false
ISOLATION_ON=false
HOST_IP=""
DOCKER0_GW=""
BACKEND_CONTROL_IP=""
declare -a RESULTS=()

log() { printf '==> %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

compose() { docker compose -p "${PROJECT}" -f "${COMPOSE_FILE}" "$@"; }

guard_oneoff() {
  # guard_oneoff <subcommand>: run the guard script in a throwaway container
  # (host network + NET_ADMIN from the service definition).
  compose run --rm --no-deps -T --name "${PROJECT}-guard-oneoff-$$" "${GUARD_SERVICE}" \
    /app/guard/egress-guard.sh "$1"
}

# --- cleanup --------------------------------------------------------------

remove_preview_resources() {
  local projects project net
  # Traefik is attached to each preview's edge network (C2); detach it or
  # the networks cannot be removed after an aborted run.
  for net in $(docker network ls --format '{{.Name}}' | grep -E '^ephemeral-pr-[0-9]+-e2e-app-[0-9a-f]{6}_' || true); do
    docker network disconnect -f "${net}" "${PROJECT}-traefik" >/dev/null 2>&1 || true
  done
  projects="$(docker ps -a --filter "label=ephemeral.repo=${REPO_FULL}" \
    --format '{{.Label "com.docker.compose.project"}}' 2>/dev/null | sort -u)"
  for project in ${projects}; do
    [[ -n "${project}" ]] || continue
    (cd / && docker compose -p "${project}" down -v --rmi local --remove-orphans >/dev/null 2>&1) || true
  done
  docker ps -aq --filter "label=ephemeral.repo=${REPO_FULL}" | xargs -r docker rm -f >/dev/null 2>&1 || true
  docker volume ls -q --filter "label=ephemeral.repo=${REPO_FULL}" | xargs -r docker volume rm -f >/dev/null 2>&1 || true
  docker network ls -q --filter "label=ephemeral.repo=${REPO_FULL}" | xargs -r docker network rm >/dev/null 2>&1 || true
  docker network ls --format '{{.Name}}' | grep -E '^ephemeral-pr-[0-9]+-e2e-app-[0-9a-f]{6}_' \
    | xargs -r docker network rm >/dev/null 2>&1 || true
  # Preview images are named after the compose project: ephemeral-pr-<n>-<scope>-<service>.
  docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '^ephemeral-pr-[0-9]+-e2e-app-[0-9a-f]{6}' \
    | xargs -r docker rmi -f >/dev/null 2>&1 || true
  # The repo's isolated buildx builder (container + BuildKit state volume).
  local builder
  for builder in $(docker ps -a --format '{{.Names}}' | grep -E '^buildx_buildkit_ephemeral-b-e2e-app-[0-9a-f]{6}0$' || true); do
    docker rm -f -v "${builder}" >/dev/null 2>&1 || true
    docker volume rm -f "${builder}_state" >/dev/null 2>&1 || true
  done
}

cleanup() {
  local rc=$?
  set +e
  if [[ "${KEEP}" == "1" ]]; then
    warn "E2E_KEEP=1: leaving the stack, previews, guard rules and ${TMP} in place."
    return "${rc}"
  fi
  log "Cleaning up"
  if [[ "${STACK_STARTED}" == true && -n "${COMPOSE_FILE}" ]]; then
    if [[ "${rc}" -ne 0 ]]; then
      compose logs --tail=80 "${BACKEND_SERVICE}" 2>/dev/null | sed 's/^/  backend| /' >&2
      compose logs --tail=30 "${GUARD_SERVICE}" 2>/dev/null | sed 's/^/  guard| /' >&2
    fi
  fi
  remove_preview_resources
  if [[ -n "${COMPOSE_FILE}" && -f "${COMPOSE_FILE}" ]]; then
    # The rules are host-global: remove them only if this run created them.
    # Purge while the project still exists (a one-off `compose run` after
    # `down` proved unreliable), with the guard stopped so it cannot
    # re-install them.
    if [[ "${PURGE_GUARD_ON_EXIT}" == true ]]; then
      compose stop "${GUARD_SERVICE}" >/dev/null 2>&1
      local purge_out
      if ! purge_out="$(guard_oneoff purge 2>&1)"; then
        warn "could not purge the e2e egress guard rules:"
        printf '%s\n' "${purge_out}" | sed 's/^/  guard| /' >&2
      fi
    fi
    compose down -v --rmi local --remove-orphans >/dev/null 2>&1
    docker image rm "${E2E_IMAGE}" >/dev/null 2>&1
    docker network rm "${CONTROL_NETWORK}" >/dev/null 2>&1 # if `compose run` recreated it
  fi
  if [[ "${CREATED_NETWORK}" == true ]]; then
    docker network rm "${PROXY_NETWORK}" >/dev/null 2>&1
  fi
  if [[ "${CREATED_BUILD_NETWORK}" == true ]]; then
    docker network rm "${BUILD_NETWORK}" >/dev/null 2>&1 # fails (kept) while builders use it
  fi
  [[ -n "${MOCK_PID}" ]] && kill "${MOCK_PID}" 2>/dev/null
  [[ -n "${GIT_PID}" ]] && kill "${GIT_PID}" 2>/dev/null
  [[ -n "${LISTENER_PID}" ]] && kill "${LISTENER_PID}" 2>/dev/null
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

refuse_foreign_guard() {
  # Guard rules are host-global (same chains for every guard): a second
  # guard would fight the real one and the exit purge would strip it.
  if docker ps -a --format '{{.Names}}' | grep -q -x -F "${PROD_GUARD_CONTAINER}"; then
    die "container ${PROD_GUARD_CONTAINER} exists: its host firewall rules are shared with the e2e guard; run the e2e elsewhere"
  fi
}

decide_isolation() {
  case "${ISOLATION}" in
    0) ISOLATION_ON=false ;;
    1)
      [[ "$(uname -s)" == Linux ]] || die "E2E_ISOLATION=1 needs a Linux Docker host"
      ISOLATION_ON=true
      ;;
    auto) if [[ "$(uname -s)" == Linux ]]; then ISOLATION_ON=true; fi ;;
    *) die "E2E_ISOLATION must be auto, 1 or 0" ;;
  esac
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

branch_for() { if [[ "$1" == "${PR}" ]]; then echo feature; else echo "feature$1"; fi; }

commit_fixture() {
  # commit_fixture <message> [pr] -> prints the new SHA and updates refs/pull/<pr>/head.
  local pr="${2:-${PR}}"
  git_fixture add -A >/dev/null
  git_fixture commit -q -m "$1" >/dev/null
  git_fixture push -q --force "${TMP}/git/e2e/app.git" \
    "HEAD:refs/heads/$(branch_for "${pr}")" "HEAD:refs/pull/${pr}/head" >/dev/null
  git_fixture rev-parse HEAD
}

pr_head() {
  git --git-dir="${TMP}/git/e2e/app.git" rev-parse --verify -q "refs/pull/$1/head" 2>/dev/null || true
}

write_app() {
  # write_app <version> [broken|probe|add-probe|evil-label|image-hijack]
  cat >"${TMP}/work/index.html" <<EOF
<!doctype html><title>e2e</title><p>ephemeral e2e version $1</p>
EOF
  rm -f "${TMP}/work/compose.yaml" # only image-hijack ships a compose file
  case "${2:-}" in
    add-probe)
      # H3: Dockerfile ADDs are fetched by the builder itself, not by a RUN
      # step. Two independent stages (BuildKit runs them in parallel) fetch
      # nonce files the host listener serves; with an isolated builder on
      # the guarded bridge neither request may reach the listener.
      cat >"${TMP}/work/Dockerfile" <<EOF
FROM python:3.12-alpine AS host
ADD http://${HOST_IP}:${LISTEN_PORT}/${ADD_NONCE}-host /x
FROM python:3.12-alpine AS gw
ADD http://${DOCKER0_GW}:${LISTEN_PORT}/${ADD_NONCE}-gw /x
FROM python:3.12-alpine
COPY --from=host /x /host
COPY --from=gw /x /gw
CMD ["sh", "-c", "exec python -m http.server \"\$PORT\""]
EOF
      ;;
    evil-label)
      # H1: a router smuggled in through an image label (never through
      # compose labels, which the policy already rejects).
      cat >"${TMP}/work/Dockerfile" <<'EOF'
FROM python:3.12-alpine
LABEL traefik.enable=true \
      traefik.http.routers.evil.rule="HostRegexp(`.+`)" \
      traefik.http.routers.evil.priority=100000
WORKDIR /srv
COPY index.html .
ENV PORT=3000
CMD ["sh", "-c", "exec python -m http.server \"$PORT\""]
EOF
      ;;
    image-hijack)
      # C1: a built service that tries to tag itself as the backend image.
      write_app "$1"
      cat >"${TMP}/work/compose.yaml" <<EOF
services:
  web:
    build: .
    image: ${E2E_IMAGE}
    labels: {ephemeral.web: "true"}
    environment: {PORT: "3000"}
EOF
      ;;
    broken)
      cat >"${TMP}/work/Dockerfile" <<'EOF'
FROM python:3.12-alpine
RUN echo "intentionally broken e2e build" && exit 1
EOF
      ;;
    probe)
      # The RUN step probes from the build network (the isolated builder's
      # ephbuild0 bridge, or docker0 with EPHEMERAL_BUILDER=daemon) and
      # bakes the results into a file the preview serves. The public ADD
      # proves builder-side fetches still reach the internet (H3).
      cp "${TMP}/probe.py" "${TMP}/work/probe.py"
      python3 -c 'import secrets; print(secrets.token_hex(16))' >"${TMP}/work/nonce.txt" # defeat the build cache
      cat >"${TMP}/work/Dockerfile" <<EOF
FROM python:3.12-alpine
WORKDIR /srv
ADD ${PUBLIC_URL} public-add.html
COPY index.html probe.py nonce.txt ./
RUN python probe.py ${PROBE_TIMEOUT} $(build_probe_targets) > probe.txt && cat probe.txt
ENV PORT=3000
CMD ["sh", "-c", "exec python -m http.server \"\$PORT\""]
EOF
      ;;
    *)
      cat >"${TMP}/work/Dockerfile" <<'EOF'
FROM python:3.12-alpine
WORKDIR /srv
COPY index.html .
ENV PORT=3000
CMD ["sh", "-c", "exec python -m http.server \"$PORT\""]
EOF
      ;;
  esac
}

set_mock_head() {
  # set_mock_head <sha> [state] [pr]: update one PR in the mock's state file.
  python3 - "${TMP}/state.json" "${REPO_FULL}#${3:-${PR}}" "$1" "${2:-open}" "$(branch_for "${3:-${PR}}")" <<'EOF'
import json, os, sys
path, key, sha, state, ref = sys.argv[1:]
try:
    data = json.load(open(path))
except (FileNotFoundError, ValueError):
    data = {}
data.setdefault("pulls", {})[key] = {"sha": sha, "ref": ref, "state": state}
with open(path + ".tmp", "w") as fh:
    json.dump(data, fh)
os.replace(path + ".tmp", path)
EOF
}

send_webhook() {
  # send_webhook <action> <sha> [pr] -> HTTP status on stdout
  python3 "${TMP}/send_webhook.py" "$1" "$2" "${3:-${PR}}"
}

preview_get() {
  # preview_get [host] [path]
  curl -s -m 5 -H "Host: ${1:-${PREVIEW_HOST}}" "http://127.0.0.1:${E2E_PORT}${2:-/}" 2>/dev/null || true
}

preview_status() {
  curl -s -o /dev/null -m 5 -w '%{http_code}' -H "Host: ${1:-${PREVIEW_HOST}}" "http://127.0.0.1:${E2E_PORT}/" 2>/dev/null || true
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

preview_container() {
  # preview_container <pr> -> id of the PR's web container
  docker ps -q --filter "label=ephemeral.repo=${REPO_FULL}" --filter "label=ephemeral.preview=true" \
    --filter "label=ephemeral.pr=$1" | head -n1
}

served_sha_label() {
  docker ps --filter "label=ephemeral.repo=${REPO_FULL}" --filter "label=ephemeral.preview=true" \
    --filter "label=ephemeral.pr=${PR}" --format '{{.Label "ephemeral.sha"}}' | head -n1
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
  local mark='[FAIL]'
  [[ "$2" == PASS ]] && mark='[PASS]'
  [[ "$2" == SKIP ]] && mark='[SKIP]'
  RESULTS+=("$1|$2|$3")
  printf '%s %s: %s\n' "${mark}" "$1" "$3"
}

# --- egress probes --------------------------------------------------------

write_probe() {
  # probe.py <timeout> name=host:port|name=https://url ... -> "name ok|blocked detail"
  # "blocked" only ever means refused / timed out / unreachable / no DNS:
  # any TCP connect or HTTP answer (even an error status) counts as "ok".
  cat >"${TMP}/probe.py" <<'EOF'
import socket, sys, urllib.error, urllib.request

timeout = float(sys.argv[1])
for arg in sys.argv[2:]:
    name, _, target = arg.partition("=")
    try:
        if target.startswith(("http://", "https://")):
            try:
                with urllib.request.urlopen(target, timeout=timeout * 3) as resp:
                    detail = "http-%d" % resp.status
            except urllib.error.HTTPError as exc:
                detail = "http-%d" % exc.code
        else:
            host, _, port = target.rpartition(":")
            with socket.create_connection((host, int(port)), timeout=timeout):
                detail = "connected"
        print(name, "ok", detail, flush=True)
    except socket.timeout:
        print(name, "blocked", "timeout", flush=True)
    except urllib.error.URLError as exc:
        print(name, "blocked", type(exc.reason).__name__, flush=True)
    except OSError as exc:
        print(name, "blocked", type(exc).__name__, flush=True)
EOF
}

build_probe_targets() {
  printf '%s ' "host_ip=${HOST_IP}:${LISTEN_PORT}" "docker0_gw=${DOCKER0_GW}:${LISTEN_PORT}" \
    "metadata=${METADATA_IP}:80" "backend=${BACKEND_CONTROL_IP}:8000" "public=${PUBLIC_URL}"
}

probe_from() {
  # probe_from <container> <target>... : run probe.py inside a container
  docker exec -i "$1" python - "${PROBE_TIMEOUT}" "${@:2}" <"${TMP}/probe.py"
}

expect_probe() {
  # expect_probe <results-file> <ok|blocked> <name>... ; prints offending lines
  local file="$1" want="$2" name line status bad=0
  shift 2
  for name in "$@"; do
    line="$(awk -v n="${name}" '$1 == n { print; exit }' "${file}")"
    status="$(awk '{ print $2 }' <<<"${line}")"
    if [[ "${status}" != "${want}" ]]; then
      echo "${name}: expected ${want}, got '${line:-no result}'"
      bad=1
    fi
  done
  return "${bad}"
}

host_primary_ip() {
  local ip=""
  if command -v ip >/dev/null 2>&1; then
    ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{ for (i = 1; i < NF; i++) if ($i == "src") { print $(i + 1); exit } }')"
  fi
  if [[ -z "${ip}" ]] && command -v hostname >/dev/null 2>&1; then
    ip="$(hostname -I 2>/dev/null | awk '{ print $1 }')"
  fi
  printf '%s\n' "${ip}"
}

docker0_gateway() {
  local gw
  gw="$(docker network inspect bridge -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}' 2>/dev/null || true)"
  if [[ -z "${gw}" ]] && command -v ip >/dev/null 2>&1; then
    gw="$(ip -4 -o addr show docker0 2>/dev/null | awk '{ split($4, a, "/"); print a[1]; exit }')"
  fi
  printf '%s\n' "${gw}"
}

listener_up() { curl -s -o /dev/null -m 3 "http://$1:${LISTEN_PORT}/" 2>/dev/null; }

setup_isolation() {
  [[ "${ISOLATION_ON}" == true ]] || return 0
  mkdir -p "${TMP}/www"
  echo "e2e host listener" >"${TMP}/www/index.html"
  python3 -m http.server "${LISTEN_PORT}" --bind 0.0.0.0 --directory "${TMP}/www" \
    >"${TMP}/listener.log" 2>&1 &
  LISTENER_PID=$!
  HOST_IP="$(host_primary_ip)"
  DOCKER0_GW="$(docker0_gateway)"
  BACKEND_CONTROL_IP="$(docker inspect -f \
    "{{with index .NetworkSettings.Networks \"${CONTROL_NETWORK}\"}}{{.IPAddress}}{{end}}" \
    "${BACKEND_CONTAINER}" 2>/dev/null || true)"
  [[ -n "${HOST_IP}" ]] || die "could not determine the host's primary IP"
  [[ -n "${DOCKER0_GW}" ]] || die "could not determine the docker0 gateway"
  [[ -n "${BACKEND_CONTROL_IP}" ]] || die "could not determine the e2e backend's control-network IP"
  wait_until 15 listener_up "${HOST_IP}" || die "host listener on ${HOST_IP}:${LISTEN_PORT} did not come up"
  log "Isolation targets: host ${HOST_IP}, docker0 ${DOCKER0_GW}, backend ${BACKEND_CONTROL_IP}, listener :${LISTEN_PORT}"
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
  write_probe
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
number = int(sys.argv[3]) if len(sys.argv) > 3 else ${PR}
ref = "feature" if number == ${PR} else "feature%d" % number
repo = {"full_name": "${REPO_FULL}", "name": "app", "owner": {"login": "e2e"}}
state = "closed" if action == "closed" else "open"
payload = {
    "action": action,
    "number": number,
    "pull_request": {
        "number": number, "state": state, "draft": False, "merged": False, "labels": [],
        "head": {"ref": ref, "sha": sha, "repo": {"full_name": "${REPO_FULL}"}},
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
  local traefik_image postgres_image
  traefik_image="$(docker compose -f "${REPO_DIR}/docker-compose.yml" config --images traefik)" || die "could not resolve Traefik image"
  postgres_image="$(docker compose -f "${REPO_DIR}/docker-compose.yml" config --images db)" || die "could not resolve Postgres image"
  COMPOSE_FILE="${TMP}/docker-compose.e2e.yml"
  cat >"${COMPOSE_FILE}" <<EOF
name: ${PROJECT}
services:
  e2e-traefik:
    image: ${traefik_image}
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
    image: ${E2E_IMAGE}
    container_name: ${BACKEND_CONTAINER}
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
      EPHEMERAL_GUARD_CONTAINER: ${GUARD_CONTAINER}
      EPHEMERAL_ALLOW_UNGUARDED: "false"
      EPHEMERAL_TRAEFIK_CONTAINER: ${PROJECT}-traefik
      DEFAULT_PORT: "3000"
    extra_hosts: ["host.docker.internal:host-gateway"]
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ${TMP}/app-key.pem:/app/secrets/github-app.pem:ro
    depends_on:
      e2e-db:
        condition: service_healthy
      ${GUARD_SERVICE}:
        condition: service_healthy
    networks: [proxy, control]
    labels:
      ephemeral.e2e: "true"
      traefik.enable: "true"
      traefik.http.routers.ephemeral-e2e.rule: Host(\`${DOMAIN}\`)
      traefik.http.routers.ephemeral-e2e.entrypoints: web
      traefik.http.routers.ephemeral-e2e.service: ephemeral-e2e
      traefik.http.services.ephemeral-e2e.loadbalancer.server.port: "8000"

  # Same hardening as the root stack's egress-guard; same image as the
  # e2e backend (built above, never pulled). Short intervals for the test.
  ${GUARD_SERVICE}:
    image: ${E2E_IMAGE}
    pull_policy: never
    container_name: ${GUARD_CONTAINER}
    network_mode: host
    cap_drop: [ALL]
    cap_add: [NET_ADMIN, NET_RAW]
    security_opt: ["no-new-privileges:true"]
    read_only: true
    tmpfs: [/run]
    command: ["/app/guard/egress-guard.sh", "run"]
    environment:
      EPHEMERAL_GUARD_INTERVAL: "5"
    healthcheck:
      test: ["CMD", "/app/guard/egress-guard.sh", "check"]
      interval: 3s
      timeout: 10s
      retries: 2
      start_period: 5s

  e2e-db:
    image: ${postgres_image}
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
  local status
  if ! docker network inspect "${PROXY_NETWORK}" >/dev/null 2>&1; then
    docker network create "${PROXY_NETWORK}" >/dev/null
    CREATED_NETWORK=true
    log "Created network ${PROXY_NETWORK} (removed again on exit)"
  fi
  # The backend creates the build network on the first build; remove it on
  # exit only if it did not exist before this run.
  docker network inspect "${BUILD_NETWORK}" >/dev/null 2>&1 || CREATED_BUILD_NETWORK=true
  # A previous aborted run may have left the project behind.
  compose down -v --remove-orphans >/dev/null 2>&1 || true
  remove_preview_resources
  log "Building the backend image (${E2E_IMAGE})"
  STACK_STARTED=true
  compose build --quiet "${BACKEND_SERVICE}"
  status="$(guard_oneoff status 2>/dev/null | tail -n1 || true)"
  if [[ "${status}" == absent ]]; then
    PURGE_GUARD_ON_EXIT=true
  else
    warn "egress guard rules already present (${status:-unknown}); they are kept on exit"
  fi
  log "Starting the e2e stack (project ${PROJECT}, port ${E2E_PORT})"
  compose up -d --quiet-pull
  log "Waiting for the backend through Traefik"
  wait_until "${BACKEND_TIMEOUT}" backend_healthy || die "backend did not become healthy within ${BACKEND_TIMEOUT}s"
  PREVIEW_HOST="$(preview_host_for "${PR}")"
  PREVIEW_HOST2="$(preview_host_for "${PR2}")"
  [[ -n "${PREVIEW_HOST}" && -n "${PREVIEW_HOST2}" ]] || die "could not compute the preview hostnames"
  log "Preview hosts: ${PREVIEW_HOST}, ${PREVIEW_HOST2}"
}

preview_host_for() {
  compose exec -T "${BACKEND_SERVICE}" python -c \
    "from app.services.github import preview_scope; from app.services.docker import preview_hostname; print(preview_hostname($1, '${DOMAIN}', preview_scope('${REPO_FULL}')))" \
    | tr -d '[:space:]'
}

backend_healthy() {
  [[ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' -H "Host: ${DOMAIN}" "http://127.0.0.1:${E2E_PORT}/health" || true)" == 200 ]]
}

health_field() {
  curl -s -m 5 -H "Host: ${DOMAIN}" "http://127.0.0.1:${E2E_PORT}/health" 2>/dev/null \
    | python3 -c "import json, sys; print(json.load(sys.stdin).get('$1', ''))" 2>/dev/null || true
}

guard_reports() { [[ "$(health_field egress_guard)" == "$1" ]]; }

guard_container_health() {
  docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${GUARD_CONTAINER}" 2>/dev/null || true
}

guard_healthy() { [[ "$(guard_container_health)" == healthy ]]; }

# --- scenarios ------------------------------------------------------------

serves() { [[ "$(preview_status)" == 200 ]] && preview_get | grep -q "version $1"; }
serves_pr2() { [[ "$(preview_status "${PREVIEW_HOST2}")" == 200 ]] && preview_get "${PREVIEW_HOST2}" | grep -q "version pr2"; }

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

scenario_label_hijack() {
  local code sha
  write_app 30 evil-label
  sha="$(commit_fixture "e2e smuggled traefik image label")"
  set_mock_head "${sha}"
  code="$(send_webhook synchronize "${sha}")"
  [[ "${code}" == 202 ]] || { echo "webhook returned ${code}, expected 202"; return 1; }
  wait_until "${READY_TIMEOUT}" mock_comment_has "Preview failed" "${sha:0:7}" "label policy" \
    || { echo "no label-policy failure comment for ${sha:0:7}"; return 1; }
  [[ -z "$(docker ps -aq --filter "label=ephemeral.repo=${REPO_FULL}" --filter label=traefik.http.routers.evil.priority)" ]] \
    || { echo "a container carrying the smuggled router was created"; return 1; }
  [[ "$(preview_status "evil-$$.example.invalid")" != 200 ]] \
    || { echo "a catch-all router answers an arbitrary host"; return 1; }
  serves 2 || { echo "old preview (version 2) no longer served after the refused revision"; return 1; }
  echo "image-label router refused by the label policy, version 2 still served"
}

scenario_image_hijack() {
  local code sha before after
  before="$(docker image inspect -f '{{.Id}}' "${E2E_IMAGE}" 2>/dev/null || true)"
  [[ -n "${before}" ]] || { echo "backend image ${E2E_IMAGE} not found"; return 1; }
  write_app 31 image-hijack
  sha="$(commit_fixture "e2e built service tagged as the backend image")"
  set_mock_head "${sha}"
  code="$(send_webhook synchronize "${sha}")"
  [[ "${code}" == 202 ]] || { echo "webhook returned ${code}, expected 202"; return 1; }
  wait_until "${READY_TIMEOUT}" mock_comment_has "Preview failed" "${sha:0:7}" "reserved" \
    || { echo "no 'reserved image' failure comment for ${sha:0:7}"; return 1; }
  after="$(docker image inspect -f '{{.Id}}' "${E2E_IMAGE}" 2>/dev/null || true)"
  [[ "${after}" == "${before}" ]] || { echo "${E2E_IMAGE} changed: ${before} -> ${after:-missing}"; return 1; }
  serves 2 || { echo "old preview (version 2) no longer served after the refused revision"; return 1; }
  echo "image: ${E2E_IMAGE} refused, backend image ID unchanged, version 2 still served"
}

scenario_build_add() {
  [[ "${ISOLATION_ON}" == true ]] || { echo "needs a Linux Docker host (E2E_ISOLATION)"; return 3; }
  local code sha builder nets bridge
  ADD_NONCE="h3-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
  echo hit >"${TMP}/www/${ADD_NONCE}-host"
  echo hit >"${TMP}/www/${ADD_NONCE}-gw"
  # Positive control: the nonce files are reachable without the guard.
  [[ "$(curl -s -m 3 "http://${HOST_IP}:${LISTEN_PORT}/${ADD_NONCE}-host" || true)" == hit ]] \
    || { echo "listener does not serve the nonce file: inconclusive"; return 1; }
  local before_lines
  before_lines="$(wc -l <"${TMP}/listener.log")"
  write_app 5 add-probe
  sha="$(commit_fixture "e2e build-time ADD probe")"
  set_mock_head "${sha}"
  code="$(send_webhook synchronize "${sha}")"
  [[ "${code}" == 202 ]] || { echo "webhook returned ${code}, expected 202"; return 1; }
  # A dropped SYN only fails after the kernel's connect timeout (~2 min).
  wait_until $((READY_TIMEOUT + 300)) mock_comment_has "Preview failed" "${sha:0:7}" \
    || { echo "the ADD-probe build did not fail (HTTP $(preview_status))"; return 1; }
  if tail -n +"$((before_lines + 1))" "${TMP}/listener.log" | grep -q -F "${ADD_NONCE}"; then
    echo "a build-time ADD reached the host listener (guard bypass):"
    grep -F "${ADD_NONCE}" "${TMP}/listener.log"
    return 1
  fi
  builder="$(docker ps --format '{{.Names}}' | grep -E '^buildx_buildkit_ephemeral-b-e2e-app-[0-9a-f]{6}0$' | head -n1 || true)"
  [[ -n "${builder}" ]] || { echo "no isolated builder container for ${REPO_FULL}"; return 1; }
  nets="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "${builder}" | xargs)"
  [[ "${nets}" == "${BUILD_NETWORK}" ]] || { echo "builder ${builder} is on '${nets}', expected ${BUILD_NETWORK}"; return 1; }
  bridge="$(docker network inspect -f '{{index .Options "com.docker.network.bridge.name"}}' "${BUILD_NETWORK}" 2>/dev/null || true)"
  [[ "${bridge}" == ephbuild0 ]] || { echo "${BUILD_NETWORK} uses bridge '${bridge}', expected ephbuild0"; return 1; }
  serves 4 || { echo "old preview (version 4) no longer served after the failed build"; return 1; }
  echo "ADD from ${HOST_IP} and ${DOCKER0_GW} never reached the listener; builder ${builder} on ${BUILD_NETWORK} (ephbuild0)"
}

scenario_guard_active() {
  wait_until 30 guard_healthy || { echo "guard container health: $(guard_container_health)"; return 1; }
  wait_until 30 guard_reports active || { echo "/health egress_guard='$(health_field egress_guard)', expected active"; return 1; }
  docker exec "${GUARD_CONTAINER}" /app/guard/egress-guard.sh check >/dev/null \
    || { echo "egress-guard.sh check failed in the running guard"; return 1; }
  echo "guard container healthy, /health egress_guard=active"
}

scenario_build_egress() {
  [[ "${ISOLATION_ON}" == true ]] || { echo "needs a Linux Docker host (E2E_ISOLATION)"; return 3; }
  local code sha
  write_app 4 probe
  sha="$(commit_fixture "e2e build-time egress probe")"
  set_mock_head "${sha}"
  code="$(send_webhook synchronize "${sha}")"
  [[ "${code}" == 202 ]] || { echo "webhook returned ${code}, expected 202"; return 1; }
  wait_until "${READY_TIMEOUT}" serves 4 || { echo "probe revision never served (HTTP $(preview_status))"; return 1; }
  preview_get "${PREVIEW_HOST}" /probe.txt >"${TMP}/build-probe.txt"
  sed 's/^/    build| /' "${TMP}/build-probe.txt" >&2
  expect_probe "${TMP}/build-probe.txt" blocked host_ip docker0_gw metadata backend || return 1
  expect_probe "${TMP}/build-probe.txt" ok public || return 1
  echo "RUN step: host, docker0 gateway, metadata, backend blocked; ${PUBLIC_URL} ok"
}

scenario_runtime_egress() {
  [[ "${ISOLATION_ON}" == true ]] || { echo "needs a Linux Docker host (E2E_ISOLATION)"; return 3; }
  local cid net gw bridge
  cid="$(preview_container "${PR}")"
  [[ -n "${cid}" ]] || { echo "no running preview container for PR ${PR}"; return 1; }
  read -r net gw < <(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{$v.Gateway}}{{println}}{{end}}' "${cid}")
  [[ -n "${net}" && -n "${gw}" ]] || { echo "could not read the preview's network"; return 1; }
  bridge="$(docker network inspect -f '{{index .Options "com.docker.network.bridge.name"}}' "${net}" 2>/dev/null || true)"
  [[ "${bridge}" =~ ^eph[0-9a-f]{12}$ ]] || { echo "network ${net} uses bridge '${bridge}', expected eph<12 hex> (C1)"; return 1; }
  # Positive control: the listener answers from the host and through an
  # unguarded Docker bridge, so "blocked" below is the guard's doing.
  listener_up "${HOST_IP}" || { echo "host listener unreachable from the host"; return 1; }
  probe_from "${BACKEND_CONTAINER}" "control=${HOST_IP}:${LISTEN_PORT}" >"${TMP}/control-probe.txt" || true
  expect_probe "${TMP}/control-probe.txt" ok control \
    || { echo "listener unreachable from the unguarded backend: inconclusive"; return 1; }
  probe_from "${cid}" "host_ip=${HOST_IP}:${LISTEN_PORT}" "docker0_gw=${DOCKER0_GW}:${LISTEN_PORT}" \
    "own_gw=${gw}:${LISTEN_PORT}" "metadata=${METADATA_IP}:80" "backend=${BACKEND_CONTROL_IP}:8000" \
    "public=${PUBLIC_URL}" >"${TMP}/runtime-probe.txt" || { echo "docker exec probe failed"; return 1; }
  sed 's/^/    runtime| /' "${TMP}/runtime-probe.txt" >&2
  expect_probe "${TMP}/runtime-probe.txt" blocked host_ip docker0_gw own_gw metadata backend || return 1
  expect_probe "${TMP}/runtime-probe.txt" ok public || return 1
  echo "bridge ${bridge}: host, docker0/own gateway, metadata, backend blocked; ${PUBLIC_URL} ok"
}

scenario_cross_preview() {
  [[ "${ISOLATION_ON}" == true ]] || { echo "needs a Linux Docker host (E2E_ISOLATION)"; return 3; }
  local code sha cid1 cid2 ip2 name2
  write_app pr2
  sha="$(commit_fixture "e2e second PR" "${PR2}")"
  set_mock_head "${sha}" open "${PR2}"
  code="$(send_webhook opened "${sha}" "${PR2}")"
  [[ "${code}" == 202 ]] || { echo "PR ${PR2} webhook returned ${code}, expected 202"; return 1; }
  wait_until "${READY_TIMEOUT}" serves_pr2 || { echo "PR ${PR2} preview never served (HTTP $(preview_status "${PREVIEW_HOST2}"))"; return 1; }
  cid1="$(preview_container "${PR}")"
  cid2="$(preview_container "${PR2}")"
  [[ -n "${cid1}" && -n "${cid2}" ]] || { echo "missing preview containers (${cid1:-none}/${cid2:-none})"; return 1; }
  ip2="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "${cid2}" | awk '{ print $1 }')"
  name2="$(docker inspect -f '{{.Name}}' "${cid2}" | sed 's#^/##')"
  probe_from "${cid1}" "pr2_ip=${ip2}:3000" "pr2_name=${name2}:3000" >"${TMP}/cross-probe.txt" \
    || { echo "docker exec probe failed"; return 1; }
  sed 's/^/    cross| /' "${TMP}/cross-probe.txt" >&2
  expect_probe "${TMP}/cross-probe.txt" blocked pr2_ip pr2_name || return 1
  serves 4 || { echo "PR ${PR} no longer served through Traefik"; return 1; }
  serves_pr2 || { echo "PR ${PR2} not served through Traefik"; return 1; }
  echo "PR ${PR} cannot reach PR ${PR2} (${ip2}, ${name2}); both serve 200 through Traefik"
}

scenario_guard_purge() {
  local out
  docker stop "${GUARD_CONTAINER}" >/dev/null || { echo "could not stop the guard"; return 1; }
  wait_until 30 guard_reports inactive || { echo "/health egress_guard='$(health_field egress_guard)' with the guard stopped, expected inactive"; return 1; }
  guard_oneoff check >/dev/null || { echo "rules vanished when the guard stopped (must be fail-safe)"; return 1; }
  guard_oneoff purge >/dev/null 2>&1 || { echo "egress-guard.sh purge failed"; return 1; }
  if out="$(guard_oneoff check 2>&1)"; then
    echo "check still passes after purge: ${out}"
    return 1
  fi
  docker start "${GUARD_CONTAINER}" >/dev/null || { echo "could not restart the guard"; return 1; }
  wait_until 60 guard_healthy || { echo "guard not healthy after restart: $(guard_container_health)"; return 1; }
  guard_oneoff check >/dev/null || { echo "restart did not restore the rules"; return 1; }
  wait_until 30 guard_reports active || { echo "/health egress_guard='$(health_field egress_guard)' after restart"; return 1; }
  echo "stop keeps rules (/health inactive), purge fails check, restart restores (active)"
}

no_leftovers() {
  [[ -z "$(docker ps -aq --filter label=ephemeral.managed=true --filter "label=ephemeral.repo=${REPO_FULL}")" ]] \
    && [[ -z "$(docker volume ls -q --filter label=ephemeral.managed=true --filter "label=ephemeral.repo=${REPO_FULL}")" ]]
}

pr_teardown_complete() {
  local pr="$1" containers networks
  containers="$(docker ps -aq --filter label=ephemeral.managed=true --filter "label=ephemeral.repo=${REPO_FULL}" --filter "label=ephemeral.pr=${pr}")" || return 1
  networks="$(docker network ls --format '{{.Name}}')" || return 1
  [[ -z "${containers}" ]] \
    && ! grep -Eq "^ephemeral-pr-${pr}-e2e-app-[0-9a-f]{6}_" <<<"${networks}" \
    && backend_healthy
}

scenario_close() {
  local code pr sha
  for pr in "${PR}" "${PR2}"; do
    sha="$(pr_head "${pr}")"
    [[ -n "${sha}" ]] || continue
    set_mock_head "${sha}" closed "${pr}"
    code="$(send_webhook closed "${sha}" "${pr}")"
    [[ "${code}" == 202 ]] || { echo "PR ${pr} close webhook returned ${code}, expected 202"; return 1; }
    # Detaching Traefik from a preview bridge changes its network endpoints.
    # Wait for that teardown and a healthy route before the next webhook.
    wait_until "${CLOSE_TIMEOUT}" pr_teardown_complete "${pr}" || {
      echo "PR ${pr} teardown or backend route did not settle"; return 1;
    }
  done
  wait_until "${CLOSE_TIMEOUT}" no_leftovers || {
    echo "leftovers after ${CLOSE_TIMEOUT}s: $(docker ps -a --filter "label=ephemeral.repo=${REPO_FULL}" --format '{{.Names}}' | tr '\n' ' ')"
    return 1
  }
  wait_until 30 mock_comment_has "Preview removed" || { echo "no 'Preview removed' comment"; return 1; }
  echo "zero containers/volumes for ${REPO_FULL}, removal comment posted"
}

run_scenario() {
  local name="$1" fn="$2" out rc
  log "Scenario: ${name}"
  if out="$("${fn}" 2>&1)"; then rc=0; else rc=$?; fi
  case "${rc}" in
    0) record "${name}" PASS "${out##*$'\n'}" ;;
    3) record "${name}" SKIP "${out##*$'\n'}" ;;
    *) record "${name}" FAIL "${out//$'\n'/ | }" ;;
  esac
}

# Scenario functions run in a subshell (command substitution), so state
# they create (new SHAs) is recomputed here from the fixture repo.
refresh_shas() {
  local head
  head="$(pr_head "${PR}")"
  case "$1" in
    push) SHA2="${head}" ;;
    broken) SHA3="${head}" ;;
  esac
}

main() {
  require_tools
  decide_isolation
  check_disk
  refuse_foreign_previews
  refuse_foreign_guard
  trap cleanup EXIT
  setup_tmp
  setup_git
  setup_mock
  write_webhook_sender
  write_compose
  start_stack
  setup_isolation

  run_scenario "1 open -> ready" scenario_open
  run_scenario "2 push -> new content" scenario_push
  refresh_shas push
  run_scenario "3 broken push -> failed, old kept" scenario_broken
  refresh_shas broken
  run_scenario "3b image-label router refused (H1)" scenario_label_hijack
  run_scenario "3c backend image tag refused (C1)" scenario_image_hijack
  run_scenario "4 egress guard active" scenario_guard_active
  run_scenario "5 build-time egress blocked (W2.2)" scenario_build_egress
  run_scenario "5b build-time ADD blocked (H3)" scenario_build_add
  run_scenario "6 runtime egress blocked (W2.2)" scenario_runtime_egress
  run_scenario "7 previews isolated (W2.1)" scenario_cross_preview
  run_scenario "8 guard stop/purge/restore" scenario_guard_purge
  run_scenario "9 close -> zero leftovers" scenario_close

  echo
  echo "E2E summary"
  local entry failed=0 name status
  for entry in "${RESULTS[@]}"; do
    IFS='|' read -r name status _ <<<"${entry}"
    printf '  %-40s %s\n' "${name}" "${status}"
    if [[ "${status}" == SKIP && "${ISOLATION}" == 1 ]]; then failed=1; fi
    [[ "${status}" == PASS || "${status}" == SKIP ]] || failed=1
  done
  if [[ "${failed}" -ne 0 ]]; then
    echo "E2E: FAIL"
    return 1
  fi
  echo "E2E: PASS"
}

main "$@"

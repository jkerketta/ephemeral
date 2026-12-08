#!/usr/bin/env bash
# Ephemeral installer.
#
# Install (the one documented command, W3.4):
#   git clone --branch v0.1.0 https://github.com/jkerketta/ephemeral && cd ephemeral && ./installer/install.sh
#
#   ./installer/install.sh [--ci] [--skip-preflight]
#
# Runs from a release checkout and never moves it: upgrades are
# `ephemeral update`. Idempotent: safe to re-run. Never prints secret
# values back to the terminal.

set -euo pipefail

# Must equal the header line above and `ephemeral install-command`
# (tests/test_versioning.py).
INSTALL_COMMAND="git clone --branch v0.1.0 https://github.com/jkerketta/ephemeral && cd ephemeral && ./installer/install.sh"
CI_MODE=false
INTERACTIVE=false
SKIP_PREFLIGHT=false
case "${EPHEMERAL_SKIP_PREFLIGHT:-}" in
  1|true|yes) SKIP_PREFLIGHT=true ;;
esac

log()  { printf '\033[36m==>\033[0m %s\n' "$1"; }
ok()   { printf '\033[32m ✔ \033[0m%s\n' "$1"; }
warn() { printf '\033[33m ⚠ \033[0m%s\n' "$1" >&2; }
die()  { printf '\033[31m ✖ \033[0m%s\n' "$1" >&2; exit 1; }

usage() {
  cat <<'EOF'
Ephemeral installer

Usage: install.sh [--ci] [--skip-preflight]

Run it from an Ephemeral checkout:
  git clone --branch v0.1.0 https://github.com/jkerketta/ephemeral && cd ephemeral && ./installer/install.sh

Options:
  --ci     Non-interactive mode: configure only from environment variables
           (GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY_PATH, GITHUB_WEBHOOK_SECRET,
           TRAEFIK_DOMAIN, EPHEMERAL_INGRESS, CLOUDFLARE_TUNNEL_TOKEN,
           ACME_EMAIL, EPHEMERAL_TUNNEL_HOST). Unset variables keep the
           values already in .env.
  --skip-preflight
           Report failed host checks (Docker >= 24, Compose >= 2.24, 20 GB
           free disk, ports 80/443 in acme mode) as warnings and continue.
           Unsupported; same as EPHEMERAL_SKIP_PREFLIGHT=1.
  -h, --help  Show this help.

Environment:
  EPHEMERAL_SKIP_PREFLIGHT=1     Same as --skip-preflight.
  EPHEMERAL_SKIP_HOST_WARNING=1  Never show the one-time "this host does not
                                 look dedicated" warning.
EOF
}

for arg in "$@"; do
  case "${arg}" in
    --ci) CI_MODE=true ;;
    --skip-preflight) SKIP_PREFLIGHT=true ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: ${arg} (try --help)" ;;
  esac
done

prompt_reply() {
  # prompt_reply <variable> <prompt> <current> — reads from /dev/tty so the
  # script keeps working when piped through curl|bash.
  local __var="$1" __prompt="$2" __current="$3" reply=""
  if [[ "${INTERACTIVE}" == true ]]; then
    if [[ -n "${__current}" ]]; then
      read -r -p "${__prompt} [keep current]: " reply </dev/tty || true
    else
      read -r -p "${__prompt}: " reply </dev/tty || true
    fi
  fi
  printf -v "${__var}" '%s' "${reply}"
}

prompt_secret() {
  # prompt_secret <variable> <prompt> <current> — silent read from /dev/tty.
  local __var="$1" __prompt="$2" __current="$3" reply=""
  if [[ "${INTERACTIVE}" == true ]]; then
    if [[ -n "${__current}" ]]; then
      read -rs -p "${__prompt} [keep current]: " reply </dev/tty || true
    else
      read -rs -p "${__prompt}: " reply </dev/tty || true
    fi
    echo >&2
  fi
  printf -v "${__var}" '%s' "${reply}"
}

valid_hostname() {
  # valid_hostname <value> — rejects characters that would break the
  # Traefik Host(`...`) rule (backticks), whitespace and URL parts.
  local value="$1"
  [[ -n "${value}" ]] || return 1
  [[ "${value}" != *'`'* && "${value}" != *[[:space:]]* && "${value}" != */* ]]
}

valid_ingress() {
  case "$1" in
    local|cloudflare-tunnel|acme) return 0 ;;
    *) return 1 ;;
  esac
}

upsert_env_values() {
  # upsert_env_values <env_file> <key=value>... — rewrites keys, never echoes values.
  local env_file="$1"
  shift
  local tmp_file keys_regex="" kv
  for kv in "$@"; do
    keys_regex+="${kv%%=*}|"
  done
  keys_regex="^(${keys_regex%|})="
  tmp_file="$(mktemp)"
  grep -Ev "${keys_regex}" "${env_file}" >"${tmp_file}" || true
  for kv in "$@"; do
    printf '%s\n' "${kv}" >>"${tmp_file}"
  done
  mv "${tmp_file}" "${env_file}"
}

# ---------------------------------------------------------------------------
# 1. Platform and Docker prerequisites
# ---------------------------------------------------------------------------
OS="$(uname -s)"
ARCH="$(uname -m)"

# Only Linux x86_64 is supported; anything else is best effort (the
# preflight below warns and continues).
case "${OS}" in
  Darwin) PLATFORM="macOS" ;;
  Linux)  PLATFORM="Linux" ;;
  *)      PLATFORM="${OS}" ;;
esac

log "Detected ${PLATFORM} (${ARCH})"

# Resolve the checkout this script belongs to. There is no clone fallback:
# the documented install is a tagged clone, and re-runs never move it.
SCRIPT_FILE="${BASH_SOURCE[0]:-}"
REPO_DIR=""
if [[ -n "${SCRIPT_FILE}" && -f "${SCRIPT_FILE}" ]]; then
  GUESS_DIR="$(cd "$(dirname "${SCRIPT_FILE}")/.." && pwd)"
  if [[ -f "${GUESS_DIR}/docker-compose.yml" && -f "${GUESS_DIR}/installer/ephemeral-cli.py" ]]; then
    REPO_DIR="${GUESS_DIR}"
  fi
fi
if [[ -z "${REPO_DIR}" ]]; then
  die "install.sh must run from an Ephemeral checkout. Install with:
  ${INSTALL_COMMAND}"
fi
CLI="${REPO_DIR}/installer/ephemeral-cli.py"

if ! command -v python3 >/dev/null 2>&1; then
  die "python3 is required (the 'ephemeral' CLI is a Python 3 script).
  Fix: sudo apt-get install -y python3   (macOS: xcode-select --install)"
fi

run_preflight() {
  # run_preflight <cli preflight args...> — exits on a hard failure.
  local args=(preflight "$@")
  [[ "${SKIP_PREFLIGHT}" == true ]] && args+=(--warn-only)
  [[ "${CI_MODE}" == true ]] && args+=(--non-interactive)
  python3 "${CLI}" "${args[@]}" || die "Preflight failed (see the fixes above). To continue anyway, unsupported: re-run with --skip-preflight."
}

if ! command -v docker >/dev/null 2>&1; then
  warn "Docker is required but not installed."
  echo
  if [[ "${PLATFORM}" == "macOS" ]]; then
    echo "Install Docker Desktop for macOS:"
    echo "  1. Download: https://www.docker.com/products/docker-desktop/"
    echo "  2. Or via Homebrew: brew install --cask docker"
    echo "  3. Launch Docker Desktop once and wait for it to finish starting."
  else
    echo "Install Docker Engine for Linux:"
    echo "  curl -fsSL https://get.docker.com | sh"
    echo "  sudo systemctl enable --now docker"
    echo "  sudo usermod -aG docker \"\$USER\"   # then log out and back in"
  fi
  echo
  echo "Then re-run this installer."
  exit 1
fi
ok "docker CLI found"

if ! docker info >/dev/null 2>&1; then
  warn "The Docker daemon is not running."
  if [[ "${PLATFORM}" == "macOS" ]]; then
    die "Launch Docker Desktop, wait for it to start, then re-run this installer."
  else
    die "Start it with: sudo systemctl start docker  — then re-run this installer."
  fi
fi
ok "Docker daemon is running"

if ! docker compose version >/dev/null 2>&1; then
  warn "The Docker Compose v2 plugin is required ('docker compose' subcommand)."
  if [[ "${PLATFORM}" == "macOS" ]]; then
    die "Update Docker Desktop to a recent version (Compose v2 ships with it), then retry."
  else
    echo "Debian/Ubuntu: sudo apt-get install docker-compose-plugin"
    echo "Fedora/RHEL:   sudo dnf install docker-compose-plugin"
    echo "Manual:        https://docs.docker.com/compose/install/linux/#install-the-plugin-manually"
    die "Install the Compose v2 plugin, then re-run this installer."
  fi
fi
ok "docker compose v2 found"

# ---------------------------------------------------------------------------
# 2. Host preflight (W3.5/W2.8): platform, Docker/Compose versions, disk,
#    one-time dedicated-host warning. Ports are checked once the ingress
#    mode is known (section 3).
# ---------------------------------------------------------------------------
run_preflight --only host
ok "Using Ephemeral $(python3 "${CLI}" --version | awk '{print $2}') at ${REPO_DIR} (upgrade later with 'ephemeral update')"

# ---------------------------------------------------------------------------
# 3. Prepare .env
# ---------------------------------------------------------------------------
ENV_FILE="${REPO_DIR}/.env"
if [[ ! -f "${ENV_FILE}" ]]; then
  cp "${REPO_DIR}/.env.example" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  ok "Created ${ENV_FILE} from .env.example"
  # Fresh install: generate a random Postgres password (never echoed).
  generate_secret() {
    if command -v openssl >/dev/null 2>&1; then
      openssl rand -hex 24
    elif command -v xxd >/dev/null 2>&1; then
      head -c 24 /dev/urandom | xxd -p -c 48
    else
      head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'
    fi
  }
  PG_PASSWORD="$(generate_secret)"
  if [[ -n "${PG_PASSWORD}" ]]; then
    upsert_env_values "${ENV_FILE}" "POSTGRES_PASSWORD=${PG_PASSWORD}"
    ok "Generated POSTGRES_PASSWORD (value not displayed)"
  else
    warn "Could not generate POSTGRES_PASSWORD; compose will use its default."
  fi
  unset PG_PASSWORD
else
  ok "Using existing ${ENV_FILE}"
fi

read_env_value() {
  # read_env_value <key> — prints the value or an empty string.
  awk -F= -v key="$1" '$1 ~ "^#" {next} $1 == key {sub(/^[^=]*=/, "", $0); print; exit}' "${ENV_FILE}"
}

CURRENT_APP_ID="$(read_env_value GITHUB_APP_ID)"
CURRENT_KEY_PATH="$(read_env_value GITHUB_APP_PRIVATE_KEY_PATH)"
CURRENT_WEBHOOK_SECRET="$(read_env_value GITHUB_WEBHOOK_SECRET)"
CURRENT_DOMAIN="$(read_env_value TRAEFIK_DOMAIN)"
CURRENT_INGRESS="$(read_env_value EPHEMERAL_INGRESS)"
CURRENT_TUNNEL_TOKEN="$(read_env_value CLOUDFLARE_TUNNEL_TOKEN)"
CURRENT_ACME_EMAIL="$(read_env_value ACME_EMAIL)"
CURRENT_WEBHOOK_HOST="$(read_env_value EPHEMERAL_TUNNEL_HOST)"

APP_ID=""
KEY_PATH=""
WEBHOOK_SECRET=""
DOMAIN="${CURRENT_DOMAIN}"
INGRESS="${CURRENT_INGRESS:-local}"
TUNNEL_TOKEN="${CURRENT_TUNNEL_TOKEN}"
ACME_EMAIL_VALUE="${CURRENT_ACME_EMAIL}"
WEBHOOK_HOST="${CURRENT_WEBHOOK_HOST}"

if [[ "${CI_MODE}" == true ]]; then
  log "--ci mode: reading configuration from environment variables only"
  APP_ID="${GITHUB_APP_ID:-${CURRENT_APP_ID}}"
  KEY_PATH="${GITHUB_APP_PRIVATE_KEY_PATH:-${CURRENT_KEY_PATH}}"
  WEBHOOK_SECRET="${GITHUB_WEBHOOK_SECRET:-${CURRENT_WEBHOOK_SECRET}}"
  if [[ -n "${KEY_PATH}" && ! -r "${KEY_PATH}" ]]; then
    die "--ci: GITHUB_APP_PRIVATE_KEY_PATH is set but not readable: ${KEY_PATH}"
  fi
  DOMAIN="${TRAEFIK_DOMAIN:-${CURRENT_DOMAIN}}"
  INGRESS="${EPHEMERAL_INGRESS:-${CURRENT_INGRESS:-local}}"
  TUNNEL_TOKEN="${CLOUDFLARE_TUNNEL_TOKEN:-${CURRENT_TUNNEL_TOKEN}}"
  ACME_EMAIL_VALUE="${ACME_EMAIL:-${CURRENT_ACME_EMAIL}}"
  WEBHOOK_HOST="${EPHEMERAL_TUNNEL_HOST:-${CURRENT_WEBHOOK_HOST}}"
  INGRESS="$(printf '%s' "${INGRESS}" | tr '[:upper:]' '[:lower:]')"
  valid_ingress "${INGRESS}" \
    || die "--ci: EPHEMERAL_INGRESS must be local, cloudflare-tunnel or acme (got '${INGRESS}')"
  if [[ -n "${DOMAIN}" ]] && ! valid_hostname "${DOMAIN}"; then
    die "--ci: TRAEFIK_DOMAIN must be a bare hostname (no backticks, spaces or slashes)"
  fi
  if [[ -n "${WEBHOOK_HOST}" ]] && ! valid_hostname "${WEBHOOK_HOST}"; then
    die "--ci: EPHEMERAL_TUNNEL_HOST must be a bare hostname (no backticks, spaces or slashes)"
  fi
else
  # Prompts read from /dev/tty, so they work even when piped via curl|bash.
  if [[ -r /dev/tty && -w /dev/tty ]]; then
    INTERACTIVE=true
    echo
    log "Configure your GitHub App (press Enter to keep existing values)"
    prompt_reply APP_ID "GitHub App ID" "${CURRENT_APP_ID}"
    if [[ -z "${APP_ID}" ]]; then
      APP_ID="${CURRENT_APP_ID}"
    fi
    while :; do
      prompt_reply KEY_PATH "Path to the GitHub App private key (.pem)" "${CURRENT_KEY_PATH}"
      if [[ -z "${KEY_PATH}" ]]; then
        # Empty reply keeps the stored value untouched so Enter always escapes
        # the prompt; kept paths are never re-validated against this host.
        KEY_PATH="${CURRENT_KEY_PATH}"
        if [[ -n "${KEY_PATH}" ]]; then
          warn "Keeping stored key path without re-validating it: ${KEY_PATH}"
        fi
        break
      fi
      if [[ ! -r "${KEY_PATH}" ]]; then
        warn "File not found or not readable: ${KEY_PATH}"
        continue
      fi
      # Newly typed paths are made absolute before they are written to .env.
      KEY_PATH="$(cd "$(dirname "${KEY_PATH}")" && pwd)/$(basename "${KEY_PATH}")"
      break
    done
    prompt_secret WEBHOOK_SECRET "GitHub webhook secret" "${CURRENT_WEBHOOK_SECRET}"
    if [[ -z "${WEBHOOK_SECRET}" ]]; then
      WEBHOOK_SECRET="${CURRENT_WEBHOOK_SECRET}"
    fi

    echo
    log "Configure ingress (docs/INGRESS.md; press Enter to keep existing values)"
    REPLY_VALUE=""
    while :; do
      prompt_reply REPLY_VALUE "Preview domain, e.g. preview.example.com or 127.0.0.1.sslip.io (current: ${CURRENT_DOMAIN:-unset})" "${CURRENT_DOMAIN}"
      if [[ -z "${REPLY_VALUE}" ]]; then break; fi
      if valid_hostname "${REPLY_VALUE}"; then DOMAIN="${REPLY_VALUE}"; break; fi
      warn "Enter a bare hostname (no backticks, spaces or slashes)."
    done
    while :; do
      prompt_reply REPLY_VALUE "Ingress mode: local | cloudflare-tunnel | acme (current: ${INGRESS})" "${INGRESS}"
      REPLY_VALUE="$(printf '%s' "${REPLY_VALUE}" | tr '[:upper:]' '[:lower:]')"
      if [[ -z "${REPLY_VALUE}" ]]; then break; fi
      if valid_ingress "${REPLY_VALUE}"; then INGRESS="${REPLY_VALUE}"; break; fi
      warn "Choose one of: local, cloudflare-tunnel, acme."
    done
    if [[ "${INGRESS}" == "cloudflare-tunnel" ]]; then
      prompt_secret REPLY_VALUE "Cloudflare tunnel token" "${CURRENT_TUNNEL_TOKEN}"
      if [[ -n "${REPLY_VALUE}" ]]; then TUNNEL_TOKEN="${REPLY_VALUE}"; fi
    fi
    if [[ "${INGRESS}" == "acme" ]]; then
      prompt_reply REPLY_VALUE "Let's Encrypt account email (current: ${CURRENT_ACME_EMAIL:-unset})" "${CURRENT_ACME_EMAIL}"
      if [[ -n "${REPLY_VALUE}" ]]; then ACME_EMAIL_VALUE="${REPLY_VALUE}"; fi
    fi
    while :; do
      prompt_reply REPLY_VALUE "Webhook hostname GitHub delivers to, e.g. ephemeral.example.com (current: ${CURRENT_WEBHOOK_HOST:-unset})" "${CURRENT_WEBHOOK_HOST}"
      if [[ -z "${REPLY_VALUE}" ]]; then break; fi
      if valid_hostname "${REPLY_VALUE}"; then WEBHOOK_HOST="${REPLY_VALUE}"; break; fi
      warn "Enter a bare hostname (no https://, path, backticks or spaces)."
    done
    unset REPLY_VALUE
  else
    warn "No terminal available for prompts; using existing .env values (use --ci for explicit env-var configuration)."
  fi
fi

if [[ -z "${APP_ID}" ]]; then
  warn "GITHUB_APP_ID is not set; set it later in ${ENV_FILE}."
fi
if [[ -z "${KEY_PATH}" ]]; then
  warn "GITHUB_APP_PRIVATE_KEY_PATH is not set; set it later in ${ENV_FILE}."
fi
INIT_PENDING=false
if [[ -z "${WEBHOOK_SECRET}" && -z "${APP_ID}" ]]; then
  # No GitHub App yet: the intended next step is `ephemeral init`, which
  # creates the App and writes GITHUB_WEBHOOK_SECRET. Nothing runs until
  # then: `ephemeral start` refuses a blank secret and /webhook answers 503.
  INIT_PENDING=true
  warn "GITHUB_WEBHOOK_SECRET is not set yet; run 'ephemeral init' next (it creates the GitHub App and the secret). 'ephemeral start' refuses to run until then."
elif [[ -z "${WEBHOOK_SECRET}" ]]; then
  # Fail closed: an App is configured by hand but has no secret, so anyone
  # who finds the tunnel URL could forge signed webhooks and make Ephemeral
  # build and run attacker-chosen code on the host.
  die "GITHUB_WEBHOOK_SECRET is not set but GITHUB_APP_ID is; refusing to complete the install.
  Fix: edit ${ENV_FILE} and set GITHUB_WEBHOOK_SECRET=<the App's webhook secret>
       (e.g. \$(openssl rand -hex 32), also entered in the App settings), then
       re-run this installer, or run 'ephemeral init' to create a new App."
fi

umask 077
UPSERT_ARGS=()
if [[ -n "${APP_ID}" ]]; then
  UPSERT_ARGS+=("GITHUB_APP_ID=${APP_ID}")
fi
if [[ -n "${KEY_PATH}" ]]; then
  UPSERT_ARGS+=("GITHUB_APP_PRIVATE_KEY_PATH=${KEY_PATH}")
fi
if [[ -n "${WEBHOOK_SECRET}" ]]; then
  UPSERT_ARGS+=("GITHUB_WEBHOOK_SECRET=${WEBHOOK_SECRET}")
fi
# Ingress: TRAEFIK_CERTRESOLVER follows the mode so the backend's
# websecure router only requests certificates in acme mode.
UPSERT_ARGS+=("EPHEMERAL_INGRESS=${INGRESS}")
if [[ "${INGRESS}" == "acme" ]]; then
  UPSERT_ARGS+=("TRAEFIK_CERTRESOLVER=le")
else
  UPSERT_ARGS+=("TRAEFIK_CERTRESOLVER=")
fi
if [[ -n "${DOMAIN}" ]]; then
  UPSERT_ARGS+=("TRAEFIK_DOMAIN=${DOMAIN}")
fi
if [[ -n "${WEBHOOK_HOST}" ]]; then
  UPSERT_ARGS+=("EPHEMERAL_TUNNEL_HOST=${WEBHOOK_HOST}")
fi
if [[ -n "${TUNNEL_TOKEN}" ]]; then
  UPSERT_ARGS+=("CLOUDFLARE_TUNNEL_TOKEN=${TUNNEL_TOKEN}")
fi
if [[ -n "${ACME_EMAIL_VALUE}" ]]; then
  UPSERT_ARGS+=("ACME_EMAIL=${ACME_EMAIL_VALUE}")
fi
upsert_env_values "${ENV_FILE}" "${UPSERT_ARGS[@]}"
umask 022
ok "Configuration written to ${ENV_FILE} (values not displayed)"
unset UPSERT_ARGS WEBHOOK_SECRET

if [[ "${INGRESS}" == "cloudflare-tunnel" && -z "${TUNNEL_TOKEN}" ]]; then
  warn "CLOUDFLARE_TUNNEL_TOKEN is not set; 'ephemeral start' will refuse until it is."
fi
unset TUNNEL_TOKEN
if [[ "${INGRESS}" == "acme" && -z "${ACME_EMAIL_VALUE}" ]]; then
  warn "ACME_EMAIL is not set; 'ephemeral start' will refuse until it is."
fi
if [[ "${INGRESS}" != "local" && -z "$(read_env_value EPHEMERAL_PREVIEW_BASIC_AUTH)" ]]; then
  warn "Previews will be publicly reachable. Set EPHEMERAL_PREVIEW_BASIC_AUTH or protect *.${DOMAIN:-<domain>} with Cloudflare Access (docs/INGRESS.md)."
fi

# Ports 80/443 (hard failure only in acme mode; the CLI reads the
# ingress mode just written to .env).
EPHEMERAL_INGRESS="${INGRESS}" run_preflight --only ports

# ---------------------------------------------------------------------------
# 4. CLI on PATH
# ---------------------------------------------------------------------------
log "Installing the 'ephemeral' CLI..."
bash "${REPO_DIR}/installer/setup-cli.sh"

# ---------------------------------------------------------------------------
# 5. Done — next steps
# ---------------------------------------------------------------------------
case "${INGRESS}" in
  cloudflare-tunnel)
    EXPOSE_HINT="In the Cloudflare dashboard, route *.${DOMAIN:-<domain>} and ${WEBHOOK_HOST:-<webhook-host>}
       to http://traefik:80 (docs/INGRESS.md)." ;;
  acme)
    EXPOSE_HINT="Point DNS for *.${DOMAIN:-<domain>} and ${WEBHOOK_HOST:-<webhook-host>} at this host
       and open ports 80 and 443 (docs/INGRESS.md)." ;;
  *)
    EXPOSE_HINT="Local ingress: previews resolve on this machine only. For webhooks,
       expose port 80 with any tunnel and set EPHEMERAL_TUNNEL_HOST (docs/INGRESS.md)." ;;
esac

if [[ "${INIT_PENDING}" == true ]]; then
  APP_STEP="Create and install the GitHub App (required: it also writes
       GITHUB_WEBHOOK_SECRET, without which 'ephemeral start' refuses to run):"
else
  APP_STEP="Create and install the GitHub App, either automatically:"
fi

cat <<EOF

  Ephemeral is installed (ingress: ${INGRESS}).

  Next steps:

    1. ${APP_STEP}

         ephemeral init --webhook-host ${WEBHOOK_HOST:-<webhook-host>}

       (on a headless VM add --port 8765 and forward it first:
        ssh -L 8765:127.0.0.1:8765 <you>@<this-host>)

       or by hand: docs/GITHUB-APP.md

    2. ${EXPOSE_HINT}

    3. Start the stack:

         ephemeral start

    4. In your GitHub App settings, set the Webhook URL to:

         https://${WEBHOOK_HOST:-<webhook-host>}/webhook

  Useful commands: ephemeral status · ephemeral logs [traefik|ephemeral|egress-guard|db|cloudflared] · ephemeral doctor · ephemeral update · ephemeral stop

EOF

#!/usr/bin/env bash
# Ephemeral installer.
#
# Usage:
#   git clone https://github.com/jkerketta/ephemeral.git && cd ephemeral && ./installer/install.sh
#   ./install.sh [--ci]
#
# The curl|sh form returns when the repository goes public:
#   curl -fsSL https://raw.githubusercontent.com/jkerketta/ephemeral/main/installer/install.sh | bash
#
# Idempotent: safe to re-run. Never prints secret values back to the terminal.

set -euo pipefail

REPO_URL="${EPHEMERAL_REPO_URL:-https://github.com/jkerketta/ephemeral.git}"
INSTALL_DIR="${EPHEMERAL_INSTALL_DIR:-$HOME/.ephemeral}"
CI_MODE=false
INTERACTIVE=false

log()  { printf '\033[36m==>\033[0m %s\n' "$1"; }
ok()   { printf '\033[32m ✔ \033[0m%s\n' "$1"; }
warn() { printf '\033[33m ⚠ \033[0m%s\n' "$1" >&2; }
die()  { printf '\033[31m ✖ \033[0m%s\n' "$1" >&2; exit 1; }

usage() {
  cat <<'EOF'
Ephemeral installer

Usage: install.sh [--ci]

Options:
  --ci     Non-interactive mode: configure only from environment variables
           (GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY_PATH, GITHUB_WEBHOOK_SECRET).
  -h, --help  Show this help.

Environment overrides:
  EPHEMERAL_REPO_URL      Git URL to clone (default: upstream repo)
  EPHEMERAL_INSTALL_DIR   Install location (default: ~/.ephemeral)
EOF
}

for arg in "$@"; do
  case "${arg}" in
    --ci) CI_MODE=true ;;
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

case "${OS}" in
  Darwin) PLATFORM="macOS" ;;
  Linux)  PLATFORM="Linux" ;;
  *) die "Unsupported platform '${OS}'. Ephemeral supports macOS and Linux." ;;
esac

log "Detected ${PLATFORM} (${ARCH})"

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
# 2. Resolve / fetch the repository
# ---------------------------------------------------------------------------
SCRIPT_FILE="${BASH_SOURCE[0]:-}"
REPO_DIR="${INSTALL_DIR}"
if [[ -n "${SCRIPT_FILE}" && -f "${SCRIPT_FILE}" ]]; then
  GUESS_DIR="$(cd "$(dirname "${SCRIPT_FILE}")/.." && pwd)"
  if [[ -f "${GUESS_DIR}/docker-compose.yml" && -e "${GUESS_DIR}/.git" ]]; then
    log "Running from an existing checkout at ${GUESS_DIR}; using it directly."
    REPO_DIR="${GUESS_DIR}"
  fi
fi

if [[ ! -e "${REPO_DIR}/.git" ]]; then
  log "Cloning Ephemeral into ${INSTALL_DIR}..."
  git clone --depth 1 "${REPO_URL}" "${INSTALL_DIR}" \
    || die "Failed to clone ${REPO_URL}. Check your network and git config, then retry."
else
  log "Updating existing installation in ${REPO_DIR}..."
  git -C "${REPO_DIR}" pull --ff-only origin HEAD \
    || warn "git pull failed; keeping the existing checkout as-is."
fi
ok "Repository ready at ${REPO_DIR}"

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

APP_ID=""
KEY_PATH=""
WEBHOOK_SECRET=""

if [[ "${CI_MODE}" == true ]]; then
  log "--ci mode: reading configuration from environment variables only"
  APP_ID="${GITHUB_APP_ID:-${CURRENT_APP_ID}}"
  KEY_PATH="${GITHUB_APP_PRIVATE_KEY_PATH:-${CURRENT_KEY_PATH}}"
  WEBHOOK_SECRET="${GITHUB_WEBHOOK_SECRET:-${CURRENT_WEBHOOK_SECRET}}"
  if [[ -n "${KEY_PATH}" && ! -r "${KEY_PATH}" ]]; then
    die "--ci: GITHUB_APP_PRIVATE_KEY_PATH is set but not readable: ${KEY_PATH}"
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
if [[ -z "${WEBHOOK_SECRET}" ]]; then
  # Fail closed: without this secret anyone who finds the tunnel URL can
  # forge signed webhooks and make Ephemeral build and run attacker-chosen
  # code on the host. The backend also refuses every delivery until it is
  # configured, so completing the install would buy nothing.
  die "GITHUB_WEBHOOK_SECRET is not set; refusing to complete the install.
  Fix: edit ${ENV_FILE} and set GITHUB_WEBHOOK_SECRET=<a long random string>
       (e.g. \$(openssl rand -hex 32)), then re-run this installer."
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
umask 022
if [[ "${#UPSERT_ARGS[@]}" -gt 0 ]]; then
  upsert_env_values "${ENV_FILE}" "${UPSERT_ARGS[@]}"
  ok "Configuration written to ${ENV_FILE} (values not displayed)"
fi

# ---------------------------------------------------------------------------
# 4. CLI on PATH
# ---------------------------------------------------------------------------
log "Installing the 'ephemeral' CLI..."
bash "${REPO_DIR}/installer/setup-cli.sh"

# ---------------------------------------------------------------------------
# 5. Done — next steps
# ---------------------------------------------------------------------------
cat <<'EOF'

  Ephemeral is installed.

  Next steps:

    1. Start the stack:

         ephemeral start

    2. Expose your webhook endpoint so GitHub can reach you. Pick one:

         ngrok http 80                  (https://ngrok.com)
         cloudflared tunnel --url http://localhost:80

    3. In your GitHub App settings, point the Webhook URL at the tunnel:

         https://<your-tunnel-hostname>/webhook

  Useful commands: ephemeral status · ephemeral logs [traefik|ephemeral|db] · ephemeral stop

  Private project · https://github.com/jkerketta/ephemeral

EOF

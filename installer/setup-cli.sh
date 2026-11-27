#!/usr/bin/env bash
# Symlink the Ephemeral CLI onto PATH.
# Prefers /usr/local/bin; falls back to ~/.local/bin when not writable.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE="${SCRIPT_DIR}/ephemeral-cli.py"
CLI_NAME="ephemeral"

if [[ ! -f "${SOURCE}" ]]; then
  echo "error: ${SOURCE} not found; run this script from the repo's installer/ directory" >&2
  exit 1
fi
if [[ ! -r "${SOURCE}" ]]; then
  echo "error: ${SOURCE} is not readable" >&2
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 not found; the CLI is a Python 3 script (sudo apt-get install -y python3)" >&2
  exit 1
fi

link_into() {
  local target_dir="$1"
  mkdir -p "${target_dir}"
  ln -sfn "${SOURCE}" "${target_dir}/${CLI_NAME}"
}

if [[ -w /usr/local/bin ]] && link_into /usr/local/bin; then
  echo "Installed '${CLI_NAME}' to /usr/local/bin"
else
  BIN_DIR="${HOME}/.local/bin"
  if ! link_into "${BIN_DIR}"; then
    echo "error: could not write to /usr/local/bin or ${BIN_DIR}" >&2
    exit 1
  fi
  echo "Installed '${CLI_NAME}' to ${BIN_DIR}"

  case ":${PATH}:" in
    *":${BIN_DIR}:"*) ;;
    *)
      echo
      echo "NOTE: ${BIN_DIR} is not on your PATH. Add this to your shell profile:"
      echo "  export PATH=\"${BIN_DIR}:\$PATH\""
      ;;
  esac
fi

echo "Linked $(python3 "${SOURCE}" --version). Run 'ephemeral --help' to get started."

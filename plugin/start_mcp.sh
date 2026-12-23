#!/bin/bash

# Startup wrapper for Apple Mail MCP (.mcpb bundle and local clones).
# Builds a virtual environment on first run and again when requirements.txt
# changes. requirements.txt carries hashes, so pip rejects altered packages.
# stdout belongs to the MCP protocol: all output here goes to stderr.

set -euo pipefail

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
VENV_DIR="${SCRIPT_DIR}/venv"
REQUIREMENTS="${SCRIPT_DIR}/requirements.txt"
PYTHON_SCRIPT="${SCRIPT_DIR}/apple_mail_mcp.py"
STAMP="${VENV_DIR}/.requirements.sha256"

log_error() {
    echo "[Apple Mail MCP] $1" >&2
}

WANTED="$(/usr/bin/shasum -a 256 "${REQUIREMENTS}" | cut -d ' ' -f 1)"
INSTALLED="$(cat "${STAMP}" 2>/dev/null || true)"

if [ ! -x "${VENV_DIR}/bin/python3" ] || [ "${WANTED}" != "${INSTALLED}" ]; then
    if ! command -v python3 > /dev/null 2>&1 ||
        ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
        log_error "ERROR: Python 3.10 or later is required."
        exit 1
    fi

    log_error "Installing dependencies..."
    python3 -m venv --clear "${VENV_DIR}" >&2
    "${VENV_DIR}/bin/python3" -m pip install --quiet --disable-pip-version-check \
        --require-hashes --only-binary :all: -r "${REQUIREMENTS}" >&2

    # Written last, so an interrupted install is redone on the next start.
    echo "${WANTED}" > "${STAMP}"
    log_error "Setup complete."
fi

exec "${VENV_DIR}/bin/python3" "${PYTHON_SCRIPT}" "$@"

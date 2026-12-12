#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_STACK_DIR="/opt/arr-stack"
STACK_DIR_POINTER="/etc/arr-stack/stack_dir"

if [[ "${EUID}" -ne 0 ]]; then
    echo "This installer needs root privileges for apt, Docker, and mount management."
    echo "Re-running with sudo..."
    exec sudo -E bash "$0" "$@"
fi

# Stack directory precedence: --stack-dir, then $ARR_STACK_DIR, then the last install, then the default.
STACK_DIR=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
    case "${args[i]}" in
        --stack-dir=*) STACK_DIR="${args[i]#--stack-dir=}" ;;
        --stack-dir)
            if ((i + 1 >= ${#args[@]})); then
                echo "Error: --stack-dir needs a directory." >&2
                exit 2
            fi
            STACK_DIR="${args[i + 1]}"
            ;;
    esac
done
if [[ -z "${STACK_DIR}" && -n "${ARR_STACK_DIR:-}" ]]; then
    STACK_DIR="${ARR_STACK_DIR}"
fi
if [[ -z "${STACK_DIR}" && -r "${STACK_DIR_POINTER}" ]]; then
    STACK_DIR="$(head -n 1 "${STACK_DIR_POINTER}")"
fi
STACK_DIR="${STACK_DIR:-${DEFAULT_STACK_DIR}}"
if [[ "${STACK_DIR}" != /* ]]; then
    echo "Error: the stack directory must be an absolute path, got '${STACK_DIR}'." >&2
    exit 2
fi
STACK_DIR="${STACK_DIR%/}"
if [[ -z "${STACK_DIR}" ]]; then
    echo "Error: the stack directory must not be the filesystem root." >&2
    exit 2
fi
export ARR_STACK_DIR="${STACK_DIR}"
VENV_DIR="${STACK_DIR}/.venv"
echo "==> Stack directory: ${STACK_DIR}"

echo "==> Checking Python 3 and venv/ensurepip support..."
if ! command -v python3 >/dev/null 2>&1 || ! python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
    echo "==> Installing python3 and python3-venv..."
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq python3 python3-venv python3-pip
fi

mkdir -p "${STACK_DIR}"

if [[ ! -x "${VENV_DIR}/bin/pip" ]]; then
    rm -rf "${VENV_DIR}"
    echo "==> Creating isolated virtual environment at ${VENV_DIR}..."
    python3 -m venv "${VENV_DIR}"
fi

echo "==> Installing arr-installer dependencies..."
"${VENV_DIR}/bin/pip" install --quiet --upgrade pip
"${VENV_DIR}/bin/pip" install --quiet --editable "${SCRIPT_DIR}"

echo "==> Launching interactive *arr stack installer..."
exec "${VENV_DIR}/bin/arr-installer" "$@"

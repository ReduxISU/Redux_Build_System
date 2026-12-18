#!/usr/bin/env bash
set -euo pipefail

VERSION="${VERSION:-latest}"
REPO="${REPO:-https://github.com/ReduxISU/Redux_Build_System}"

# Install system-wide: features run as root, but every user in the container needs `rbs`.
export UV_INSTALL_DIR="/usr/local/bin"
export UV_TOOL_BIN_DIR="/usr/local/bin"
export UV_TOOL_DIR="/usr/local/share/uv/tools"
export UV_PYTHON_INSTALL_DIR="/usr/local/share/uv/python"
export INSTALLER_NO_MODIFY_PATH=1

if ! command -v curl >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y --no-install-recommends ca-certificates curl git
  rm -rf /var/lib/apt/lists/*
fi

if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi

SRC="$(mktemp -d)"
git clone --quiet "${REPO}" "${SRC}"
if [ "${VERSION}" != "latest" ]; then
  git -C "${SRC}" checkout --quiet "${VERSION}"
fi

# Install rbs's dependencies at the versions in its uv.lock, the ones its own tests ran against.
# `uv tool install` ignores the lock, so without these constraints every typer/rich/requests release
# would reach every repo's CI untested.
uv export --project "${SRC}" --frozen --no-dev --no-emit-project --no-hashes --quiet -o "${SRC}/constraints.txt"

# --python 3.12 makes this work on images with no Python (dotnet, node): uv fetches a managed one.
uv tool install --python 3.12 --constraints "${SRC}/constraints.txt" "${SRC}"
# Kept beside the tool so the pins can be checked (and read when debugging a CI run).
cp "${SRC}/constraints.txt" "${UV_TOOL_DIR}/redux-build/constraints.txt"
rm -rf "${SRC}"

chmod -R a+rX /usr/local/share/uv

rbs --version

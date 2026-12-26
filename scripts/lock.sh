#!/bin/sh
# Write the Python lock files (exact versions and hashes) for Python 3.14 on Alpine x86_64.
# The images and CI install from these files.
#
#   scripts/lock.sh             keep the locked versions, change only what the inputs need
#   scripts/lock.sh --upgrade   move every unpinned package to the newest release
#
# Uses uv. Without a local uv the script runs itself in the uv container (needs Docker).
set -eu
cd "$(dirname "$0")/.."

if ! command -v uv >/dev/null 2>&1; then
  exec docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD":/src -w /src \
    --entrypoint sh ghcr.io/astral-sh/uv:python3.14-alpine scripts/lock.sh "$@"
fi

# compile <output> <what it covers> <uv input arguments...>
compile() {
  out=$1
  about=$2
  shift 2
  # The output file stays in place while uv runs: uv keeps the versions it finds there.
  uv pip compile --quiet --no-header --generate-hashes \
    --python-version 3.14 --python-platform x86_64-unknown-linux-musl \
    --override scripts/lock-overrides.txt --output-file "$out" $upgrade "$@"
  {
    printf '# %s\n' "$about"
    echo '# Generated file, do not edit. Regenerate with: scripts/lock.sh'
    echo '# NOT in this file, because Alpine provides them (apk, see deploy/worker/Dockerfile):'
    echo '#   onnxruntime (py3-onnxruntime), opencv-python[-headless] (py3-opencv), numpy (py3-numpy),'
    echo '#   pyclipper (py3-pyclipper), and their dependencies.'
    grep -v '^# ' "$out" || true
  } > "$out.tmp"
  mv "$out.tmp" "$out"
}

upgrade=""
case "${1:-}" in
  "") ;;
  --upgrade) upgrade="--upgrade" ;;
  *) echo "usage: scripts/lock.sh [--upgrade]" >&2; exit 2 ;;
esac

compile requirements.txt "Locked runtime dependencies of reeldex (worker image; web is a subset)." \
  pyproject.toml
compile requirements-dev.txt "Locked runtime and dev/test dependencies (CI)." \
  pyproject.toml --extra dev --constraint requirements.txt
compile deploy/web/requirements.txt "Locked dependencies of the web image." \
  deploy/web/requirements.in --constraint requirements.txt
compile deploy/radicale/requirements.txt "Locked dependencies of the Radicale image." \
  deploy/radicale/requirements.in --constraint requirements.txt

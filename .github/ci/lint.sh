#!/bin/sh
# Runs inside the Alpine container (see lint job). /work is the checkout.
set -eu
cd /work
apk add --no-cache --upgrade ca-certificates git ffmpeg python3 py3-pip uv \
  py3-onnxruntime py3-opencv py3-numpy py3-pyclipper >/dev/null
git config --global --add safe.directory /work

echo "::group::Lock files match their inputs"
# uv keeps the locked versions, so only a changed input changes a lock.
UV_PYTHON_DOWNLOADS=never scripts/lock.sh
if ! git diff --exit-code -I '^[[:space:]]*#' -- requirements.txt requirements-dev.txt \
    deploy/web/requirements.txt deploy/radicale/requirements.txt; then
  echo "The Python lock files are out of date." >&2
  echo "Run scripts/lock.sh (needs uv or Docker) and commit the changed files." >&2
  exit 1
fi
echo "::endgroup::"

# Same way as deploy/worker/Dockerfile: onnxruntime, opencv, numpy and pyclipper come from Alpine.
python3 -m venv --without-pip --system-site-packages /opt/venv
pip --python /opt/venv/bin/python install -q --require-hashes --no-deps --ignore-installed \
  -r requirements-dev.txt
pip --python /opt/venv/bin/python install -q --no-deps -e .

echo "::group::Web and Radicale locks install and import"
python3 -m venv --without-pip /tmp/web
pip --python /tmp/web/bin/python install -q --require-hashes --no-deps -r deploy/web/requirements.txt
PYTHONPATH=src /tmp/web/bin/python -c "import uvicorn, reeldex.web.app"
python3 -m venv --without-pip /tmp/radicale
pip --python /tmp/radicale/bin/python install -q --require-hashes --no-deps -r deploy/radicale/requirements.txt
/tmp/radicale/bin/python -c "import bcrypt, radicale.app"
echo "::endgroup::"

/opt/venv/bin/ruff check src tests

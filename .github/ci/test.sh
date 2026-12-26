#!/bin/sh
# Runs inside the Alpine container (see test jobs). /work is the checkout.
# REELDEX_DATABASE_URL and REELDEX_TEST_DB come from the job.
set -eu
cd /work
git config --global --add safe.directory /work
# ffmpeg: tests/conftest.py builds a test video with it.
apk add --no-cache --upgrade ca-certificates git ffmpeg python3 py3-pip \
  py3-onnxruntime py3-opencv py3-numpy py3-pyclipper >/dev/null
python3 -m venv --without-pip --system-site-packages /opt/venv
pip --python /opt/venv/bin/python install -q --require-hashes --no-deps --ignore-installed \
  -r requirements-dev.txt
pip --python /opt/venv/bin/python install -q --no-deps -e .
# python -m: puts the repository root on sys.path (tests import each other).
exec /opt/venv/bin/python -m pytest -q

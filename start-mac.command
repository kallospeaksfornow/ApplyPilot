#!/bin/bash
# Double-click this file to open ApplyPilot. The first start installs it, which takes a few minutes.
cd "$(dirname "$0")" || exit 1
trap 'status=$?; if [ $status -ne 0 ]; then echo; read -r -p "Something went wrong. Press Enter to close. "; fi' EXIT
set -e

PY=""
for p in python3.13 python3.12 python3.11 python3; do
  if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY="$p"; break; fi
done
if [ -z "$PY" ]; then
  echo "ApplyPilot needs Python 3.11 or newer. Install it from https://www.python.org/downloads/ and open this file again."
  exit 1
fi

[ -x .venv/bin/python ] || "$PY" -m venv .venv
# Install again when ApplyPilot was updated
if ! cmp -s pyproject.toml .venv/installed.toml; then
  echo "Installing ApplyPilot. This takes a few minutes."
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -e .
  .venv/bin/python -m pip install -q --no-deps python-jobspy
  .venv/bin/python -m pip install -q pydantic tls-client requests markdownify regex curl_cffi
  .venv/bin/python -m playwright install chromium
  cp pyproject.toml .venv/installed.toml
fi
.venv/bin/python -m applypilot ui "$@"

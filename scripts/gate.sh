#!/usr/bin/env bash
# Full gate inside a Linux container: Home Assistant and its test harness do not run on Windows.
# Usage (from the repo root): docker run --rm -v "$PWD:/src" -v ruideng-venv:/venv python:3.14 bash /src/scripts/gate.sh [pytest args]
set -euo pipefail

cd /src
if [[ ! -x /venv/bin/python ]]; then
  python -m venv /venv
fi
# The venv is cached in a volume; it is reinstalled whenever requirements_test.txt changes
# (its hash is kept next to it).
stamp=/venv/.requirements.sha
if ! sha256sum --check --status "$stamp" 2>/dev/null; then
  /venv/bin/pip install --quiet --disable-pip-version-check -r requirements_test.txt
  sha256sum requirements_test.txt > "$stamp"
fi

export PYTHONDONTWRITEBYTECODE=1
# Work on a copy: a Windows bind mount reports every file as executable (ruff EXE002) and
# test runs should not write into the checkout.
rm -rf /work
mkdir /work
tar -C /src --exclude=.venv --exclude=.git --exclude='*_cache' --exclude=__pycache__ -cf - . | tar -C /work -xf -
find /work -type f -name '*.py' -exec chmod 644 {} +
cd /work
/venv/bin/ruff format --check custom_components tests
/venv/bin/ruff check custom_components tests
/venv/bin/mypy custom_components tests
/venv/bin/pytest -p no:cacheprovider "$@"

#!/usr/bin/env bash
# Render the brand artwork reproducibly (pinned fonts and renderer).
# Usage (from the repo root): docker run --rm -v "$PWD:/src" -w /src python:3.14 bash scripts/brand.sh
set -euo pipefail
apt-get update -qq
apt-get install -y -qq --no-install-recommends fonts-dejavu-core fonts-inter libcairo2 >/dev/null
pip install --quiet --disable-pip-version-check cairosvg==2.8.2
fc-cache -f >/dev/null
python scripts/brand.py

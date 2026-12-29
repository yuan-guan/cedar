#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

.venv/bin/python -m pip check
.venv/bin/python -m compileall -q backend tests scripts
.venv/bin/python -m unittest discover -v
for script in frontend/js/*.js; do
  node --check "$script"
done
node --test tests/*.test.mjs
bash -n start.sh
bash -n scripts/check.sh
git diff --check

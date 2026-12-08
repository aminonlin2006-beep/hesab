#!/usr/bin/env bash
# Hesabb — run every Phase 1 tooling check that GitHub Actions cannot run
# yet (the workflow file is guard-protected; the CI diff is pending owner
# approval in docs/tooling/pending-owner-approval/).
#
# Usage:
#   ./scripts/check_tooling.sh            # everything
#   ./scripts/check_tooling.sh --fast     # skip the slow parts (pip-audit, pytest)
#   ./scripts/check_tooling.sh --pytest   # only the parallel test run + coverage
#
# Requires the dev dependencies:  pip install -r requirements-dev.txt
# On the maintainer machine the shared venv is picked up automatically;
# elsewhere set VENV_PY to the venv python, e.g.
#   VENV_PY=.venv/bin/python ./scripts/check_tooling.sh
# All checks are report-only except ruff (same scope as CI) and mypy on the
# graduated modules in mypy.ini. Nothing here writes to the database:
# pytest runs against the test database, like CI.
set -euo pipefail
cd "$(dirname "$0")/.."

FAST=0
ONLY_PYTEST=0
for arg in "$@"; do
  case "$arg" in
    --fast) FAST=1 ;;
    --pytest) ONLY_PYTEST=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

VENV_PY="${VENV_PY:-.venv/bin/python}"
if [ -x "$VENV_PY" ]; then
  PY="$VENV_PY"
elif [ -x "$HOME/workspace/hesab-test-venv/bin/python" ]; then
  # Maintainer machine: the shared test venv (see run-tests.sh).
  PY="$HOME/workspace/hesab-test-venv/bin/python"
elif [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python" ]; then
  PY="$VIRTUAL_ENV/bin/python"
else
  PY="python3"
fi

step() { echo; echo "=== $1 ==="; }

if [ "$ONLY_PYTEST" -eq 0 ]; then
  step "ruff (same scope as CI)"
  "$PY" -m ruff check --select E9,F63,F7,F82 --output-format concise .

  step "mypy (gradual — see mypy.ini)"
  "$PY" -m mypy apps/core/types.py apps/core/listing.py apps/core/templatetags/hesabb_tags.py config/error_tracking.py

  step "djlint --lint (lint only, never reformats)"
  "$PY" -m djlint --lint --profile django templates/

  step "bandit (report-only)"
  "$PY" -m bandit -r apps config scripts -c .bandit -q || echo "bandit found issues (report-only for now)"

  if [ "$FAST" -eq 0 ]; then
    step "pip-audit (report-only)"
    "$PY" -m pip_audit || echo "pip-audit found issues (report-only for now)"
  fi
fi

if [ "$FAST" -eq 0 ]; then
  step "pytest in parallel with coverage (report-only, no fail-under yet)"
  DJANGO_SETTINGS_MODULE=config.settings.postgres \
  DJANGO_SECRET_KEY=ci-only-not-secret \
  DB_NAME=hesabb_dev DB_USER=hesabb DB_PASSWORD=ci-pass \
  DB_HOST=127.0.0.1 DB_PORT=5432 \
    "$PY" -m pytest -n auto --cov=apps --cov-report=term-missing -q --tb=short -rfE -p no:cacheprovider
fi

echo
echo "All tooling checks done."

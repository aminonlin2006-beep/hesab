"""CI guard: fail when a branch changes files that GEMINI.md marks as protected.

usage: python3 scripts/ci_guard.py BASE_REF        (e.g. origin/main)

Compares BASE_REF...HEAD (only the branch's own changes; anything merged in from main is
not counted). Claude's reviewed work lands on main first, so it never trips this guard.
Standard library only.
"""
from __future__ import annotations

import re
import subprocess
import sys

CORE_APPS = ("core", "ledger", "inventory", "commerce", "treasury", "reporting")

# Never changed, added or deleted by Gemini.
PROTECTED_PREFIXES = (
    "apps/ledger/",
    ".github/",
    "config/settings/",
    "deploy/",
    "scripts/ci_guard.py",
    "GEMINI.md",
    "AGENTS.md",
    "CLAUDE.md",
    "requirements.txt",
    "pytest.ini",
    "manage.py",
    "docs/hesabb-accounting-architecture-v4.md",
    "tests/conftest.py",
    "tests/ui_jargon.py",
    "static/css/app.css",
    "tailwind.config.js",
)
PROTECTED_FILES = {
    "apps/commerce/editing.py",
    "apps/inventory/transfers.py",
    "apps/treasury/allocations.py",
    "apps/treasury/autosettle.py",
    "apps/treasury/cash_count.py",
    "apps/treasury/cheques.py",
    "apps/treasury/multi_pay.py",
    "apps/reporting/integrity.py",
    "apps/reporting/closing.py",
    "apps/reporting/history_import.py",
    "apps/reporting/importers.py",
    "apps/reporting/reconciliation.py",
    "apps/core/locking.py",
    "apps/core/idempotency.py",
    "apps/core/permissions.py",
    "apps/core/member_limits.py",
    "apps/core/form_inputs.py",
    "apps/core/modules.py",
    "apps/core/navigation.py",
}
# Test files created by the download-toast work on gem/* branches
# (ui1, download-toast-2), not by Claude: this branch line owns
# them, so it may extend them. Anything else under tests/ stays
# protected. Without this, every future touch of these files
# trips the guard — which is why round 3 moved its test changes
# into new files instead.
BRANCH_OWNED_TESTS = {
    "tests/download_toast_harness.js",
    "tests/test_ui1_download_toast.py",
}

CORE_SERVICE = re.compile(r"^apps/(%s)/(services|models|.*_models)\.py$" % "|".join(CORE_APPS))
CORE_MIGRATION = re.compile(r"^apps/(%s)/migrations/" % "|".join(CORE_APPS))
ANY_MIGRATION = re.compile(r"^apps/[^/]+/migrations/")

# Only these additions are allowed in these two files (to plug in a new app).
ADDITIVE_ONLY = {
    "config/urls.py": re.compile(r'^\s*path\("[a-z0-9_-]+/", include\("apps\.[a-z0-9_]+\.urls"\)\),\s*$'),
}
SETTINGS_BASE = "config/settings/base.py"
SETTINGS_LINE = re.compile(r'^\s*"apps\.[a-z0-9_]+",\s*$')


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def added_and_removed(base: str, path: str) -> tuple[list[str], list[str]]:
    diff = git("diff", "-U0", f"{base}...HEAD", "--", path)
    added, removed = [], []
    for line in diff.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    return added, removed


def main() -> int:
    base = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    rows = git("diff", "--name-status", "--no-renames", f"{base}...HEAD").splitlines()
    problems: list[str] = []
    for row in rows:
        status, path = row.split("\t", 1)
        status = status[0]
        if path in ADDITIVE_ONLY or path == SETTINGS_BASE:
            rule = SETTINGS_LINE if path == SETTINGS_BASE else ADDITIVE_ONLY[path]
            added, removed = added_and_removed(base, path)
            bad = [a for a in added if a.strip() and not rule.match(a)]
            if status != "M" or removed or bad:
                problems.append(f"{path}: only new-app lines may be added here")
            continue
        if path.startswith(PROTECTED_PREFIXES) or path in PROTECTED_FILES or CORE_SERVICE.match(path):
            problems.append(f"{path}: protected file ({status})")
        elif CORE_MIGRATION.match(path):
            problems.append(f"{path}: migrations of the 6 core apps are protected ({status})")
        elif ANY_MIGRATION.match(path) and status != "A" and not path.endswith("/__init__.py"):
            exists_on_base = subprocess.run(
                ["git", "cat-file", "-e", f"{base}:{path}"], capture_output=True
            ).returncode == 0
            if exists_on_base:
                problems.append(f"{path}: a migration already on main may not change ({status})")
        elif path.startswith("tests/") and status != "A" and path not in BRANCH_OWNED_TESTS:
            exists_on_base = subprocess.run(
                ["git", "cat-file", "-e", f"{base}:{path}"], capture_output=True
            ).returncode == 0
            if exists_on_base:
                problems.append(f"{path}: existing tests may not be changed or deleted ({status})")
        elif status != "D" and (re.match(r"^hesabb-.*\.sh$", path) or path == ".env"):
            problems.append(f"{path}: must not be committed")

    print(f"### Protected files guard ({base}...HEAD, {len(rows)} changed files)")
    if problems:
        print("FAILED - these changes need Claude (see GEMINI.md section 3):")
        for p in problems:
            print(f"- {p}")
        return 1
    print("OK - no protected file changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

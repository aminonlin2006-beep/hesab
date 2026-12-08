# Changelog — «حساب»

All notable changes to the app are recorded here, newest first.
The format is loosely "Keep a Changelog": one section per release/branch,
with `Added` / `Changed` / `Fixed` subsections. Dates are Jalali where
the work happened in Tehran time; the branch name is given so a change
can be traced to its CI run.

## [Unreleased] — `gem/tooling` (Phase 1 tooling, 2026-12-08)

### Added
- Pre-commit config (ruff + djlint lint-only + detect-secrets + basic
  tidiness) — `.pre-commit-config.yaml`.
- Gradual mypy + django-stubs (`mypy.ini`): `apps.core.types`,
  `apps.core.listing` and `apps.core.templatetags.hesabb_tags` checked;
  everything else ignored until it graduates.
- djlint lint-only config (`.djlintrc`); bandit config (`.bandit`);
  coverage config (`.coveragerc`).
- `requirements-dev.txt`: dev-only dependencies, pinned.
- `scripts/check_tooling.sh`: runs ruff, mypy, djlint, bandit,
  pip-audit and pytest in parallel with coverage.
- Playwright E2E skeleton (`e2e/`): login, dashboard and new-invoice
  smoke tests in a real browser. ui1 scenarios (share dialog, download
  toast, combobox) follow after ui1 merges.
- GlitchTip-ready error tracking (`config/error_tracking.py`, wired in
  `config/wsgi.py` and `config/asgi.py`): active only when `SENTRY_DSN`
  is set; no DSN is stored in the repo.
- Docs: ADR template + ADR 0001 (`docs/adr/`), this changelog,
  `CONTRIBUTING.md` with a definition of done.
- `docs/tooling/pending-owner-approval/`: ready-to-apply diffs for the
  changes that touch guard-protected files (requirements.txt, CI
  workflow, pytest.ini, PR template, Dependabot).

### Changed
- Nothing in the app itself: Phase 1 adds tooling and docs only, no
  behaviour change, no migration, no protected file edited.

### Measured (2026-12-08, local PostgreSQL 16, this machine)
- Full pytest suite: 254 passed on `main` (the ui1 branch has more).
- Coverage baseline: 81% of `apps/` (12,611 statements) — report-only,
  no fail-under yet.
- `pytest -n auto` took 405s here vs ~300s serial: this VM has 1.5
  shared CPUs, so parallelism does not help locally; the win is on CI
  runners with more cores.

## [Unreleased] — `gem/ui1` (UI fixes, 2026-12-08)

See the ui1 branch history: submit feedback, share fallback, toast,
pagination, report dates, 404/500 pages, two-step confirms; staging
fixes for the share dialog, download toast, ledger «تهیه‌شده در —» and
combobox search. Merge to `main` is on hold until the staging re-test
of the download toast is green.

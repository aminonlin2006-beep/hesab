# Changes that need the owner's approval (guard-protected files)

Branch `gem/tooling` does not touch any guard-protected file
(`scripts/ci_guard.py` enforces the list). The changes below need those
files, so they are prepared here as exact unified diffs. Verified to
apply cleanly against `origin/main` at af51bfa (2026-12-08) and again
after ui1 merged, at c2b172d (2026-12-08 19:39). The owner approves them
all at once; nothing here is applied yet.

## How to apply (from the repo root, on the branch that should get them)

```bash
git apply docs/tooling/pending-owner-approval/requirements.txt.diff
git apply docs/tooling/pending-owner-approval/pytest.ini.diff
git apply docs/tooling/pending-owner-approval/github-workflows-tests.yml.diff
git apply docs/tooling/pending-owner-approval/github-pull-request-template.md.diff
git apply docs/tooling/pending-owner-approval/github-dependabot.yml.diff
```

Apply **all five together**: the `pytest.ini` diff adds `-n auto` and
`--cov`, which need `pytest-xdist` and `pytest-cov` — installed by the
workflow diff's `pip install -r requirements-dev.txt` step. Applying
only the `pytest.ini` diff would break CI. Measured locally: on the
1.5-CPU maintainer VM `-n auto` was slower (405s vs ~300s serial); the
speedup is expected on CI runners with more cores, not locally.

## The diffs

| Diff | What it does | Why it is protected |
| --- | --- | --- |
| `requirements.txt.diff` | Adds `sentry-sdk==3.0.2` (GlitchTip/Sentry client, runtime dep — the server runs `requirements.txt`). | `requirements.txt` |
| `pytest.ini.diff` | Adds `-n auto --cov=apps --cov-report=term-missing` to `addopts` (parallel tests + coverage report, no fail-under yet). | `pytest.ini` |
| `github-workflows-tests.yml.diff` | `test` job also installs `requirements-dev.txt`; new `tooling` job (ruff, mypy, djlint, bandit + pip-audit report-only); new `e2e` job (PostgreSQL + Chromium, runs `pytest e2e/`). | `.github/workflows/tests.yml` |
| `github-pull-request-template.md.diff` | New `.github/pull_request_template.md` with the definition of done from `CONTRIBUTING.md`. | `.github/` |
| `github-dependabot.yml.diff` | New `.github/dependabot.yml`: weekly pip + GitHub Actions updates as PRs into `dev` (Django majors excluded). | `.github/` |

## Not a diff (yet) — needs a design decision first

- **JavaScript error tracking in the browser.** The Python side is
  done (`config/error_tracking.py`, wired in `wsgi.py`/`asgi.py`), but
  browser errors need the DSN in a template, which needs a settings
  change (`config/settings/` is protected) plus a small JS snippet.
  Decide with the owner after GlitchTip is up and the DSN exists.
- **GlitchTip itself.** A separate agent is installing it on the VPS.
  When the DSN is ready, add `SENTRY_DSN=...` to the staging/production
  `.env` (never to the repo) and restart gunicorn. No Sentry account
  was created and none is needed.
- **Ruff format.** The codebase is not ruff-formatted (158 files would
  change). Reformatting is a separate owner decision, not part of
  Phase 1.

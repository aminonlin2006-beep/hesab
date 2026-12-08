# Contributing to «حساب»

Short version: read `AGENTS.md` and `GEMINI.md` first, then
`docs/CODEBASE_MAP.md` and `docs/hesabb-accounting-architecture-v4.md`.
The architecture doc is the single source of truth for accounting rules;
never invent one. The rules below are the practical summary.

## Setup

```bash
git clone https://github.com/aminonlin2006-beep/hesab.git
cd hesab
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt   # tooling only (mypy, djlint, playwright, …)
pre-commit install
playwright install chromium           # once, for the e2e suite
```

Tests need PostgreSQL 16 (SQLite is forbidden). The CI workflow
`.github/workflows/tests.yml` is the judge; the local equivalent is
`~/workspace/hesab-local-test/run-tests.sh` on the maintainer machine.

## Branches

- Work only on `dev` or on `gem/<topic>` branched from `dev`.
- Never push to, merge into, rebase or force-push `main`. Merging to
  `main` and updating the server are the owner's job, after review.
- `apps/ledger/` and the files listed in `scripts/ci_guard.py` are
  protected: if your change needs one of them, stop and report it
  (which file, what change, why) instead of editing it.

## Before every push

```bash
pre-commit run --all-files     # ruff, djlint lint, detect-secrets
./scripts/check_tooling.sh     # mypy, bandit, pip-audit, pytest -n auto + coverage
pytest e2e/ -p no:cacheprovider   # real-browser smoke tests (needs Chromium)
```

No push before the local loop is green. A red CI run means the work
is not done: open the run, read the Summary, fix, push again.

## Tests

- PostgreSQL only. Every new feature gets its own new test file
  `tests/test_<app>_<topic>.py`. Never make a test pass by deleting,
  skipping, `xfail`-ing or loosening an existing test.
- Money is integer Rials (`BigIntegerField`), quantities are `qty_milli`
  (thousandths). Never `float`. Amounts are never calculated in the
  browser.
- A feature that creates or changes a financial document must call the
  existing service function — never write journals, invoices, payments
  or stock movements directly.

## UI

- Use the shared pieces in `templates/components/` and
  `apps/core/listing.py`. Use only Tailwind classes that already exist
  in `static/css/app.css` (it cannot be rebuilt from here).
- Persian, RTL, simple words — `tests/ui_jargon.py` lists banned terms.
  No emoji. Pages must work at 390 px and from 1024 px.

## Definition of done

A change is done only when **all** of these hold:

- [ ] the cause is fixed, not the symptom — sibling places checked
- [ ] a test covers the failure (reproduced first, then fixed)
- [ ] `pre-commit run --all-files` is clean
- [ ] `./scripts/check_tooling.sh` is green
- [ ] the full pytest suite is green (local loop or CI)
- [ ] the e2e smoke tests pass, if the change touches the UI
- [ ] `CHANGELOG.md` has an entry under `[Unreleased]`
- [ ] no protected file was changed (the guard step is green)
- [ ] the PR template checklist is filled in (see `.github/` — pending
      owner approval; until then, copy the checklist from this section)

## Decisions

Architecture decisions are recorded as ADRs in `docs/adr/`
(copy `0000-template.md`). A decision without an ADR is a decision
that will be forgotten.

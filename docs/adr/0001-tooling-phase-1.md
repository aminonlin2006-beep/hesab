# ADR-0001: Tooling, Phase 1 — fewer errors, better tests, error tracking

- **Status:** accepted
- **Date:** 2026-12-08
- **Deciders:** Amin (owner), Papi (Muse)

## Context

Three CI rounds on the ui1 branch (Dec 2026: 8 failed, then 1, then 4)
and a staging re-test that failed on JavaScript behaviour all had the
same root cause: the only safety nets were the unit suite and reading
code. Template semantics (`|default:` resolving eagerly, `{% firstof %}`
stringifying dates) and browser-only behaviour (share dialog, download
toast, combobox) are invisible to both. The owner asked for tools that
make errors rarer, keep details from being forgotten, test well, and
support a professional UI — all free, no international card.

## Decision

Phase 1 (branch `gem/tooling`, from `main`):

1. **pre-commit** (ruff + djlint lint-only + detect-secrets + basic
   tidiness) so the common mistakes are caught before the push.
2. **mypy + django-stubs, gradual**: everything ignored by default,
   three small modules checked for real (`apps.core.types`,
   `apps.core.listing`, `apps.core.templatetags.hesabb_tags`). A module
   graduates only when fully annotated and green — never by loosening.
3. **djlint as lint-only** — the 110 templates are never reformatted.
4. **pip-audit + bandit as CI jobs, report-only at first.**
5. **pytest-xdist + coverage** in the test settings (report-only, no
   coverage floor yet).
6. **Playwright E2E skeleton in CI** (login, dashboard, invoice-create
   smoke). ui1 scenarios are added after ui1 merges.
7. **GlitchTip for error tracking** (self-hosted on the owner's VPS,
   Sentry-compatible SDK). `SENTRY_DSN` unset means tracking is off.
8. **Docs as code**: this ADR folder, `CHANGELOG.md`, `CONTRIBUTING.md`
   with a definition of done.

## Consequences

- Good: template and browser bugs get caught before staging; the
  `fa_jalali`-on-a-string class of bug becomes a type error; error
  reports arrive with a stack trace instead of "the button did nothing".
- Bad: contributors must install `requirements-dev.txt` and run
  `scripts/check_tooling.sh`; the E2E job makes CI a few minutes longer.
- Follow-ups: JavaScript error tracking needs a settings change
  (guard-protected — see `docs/tooling/pending-owner-approval/`); the
  coverage floor and strict mypy come only after measurement.

## Alternatives considered

- **Sentry Cloud**: rejected — needs a foreign account and a card for
  the useful tier; GlitchTip runs on the VPS the owner already pays for.
- **mypy strict on the whole codebase at once**: rejected — ~45k lines
  unannotated; would produce thousands of errors and block all work.
- **djlint reformat**: rejected — reformatting 110 templates in one go
  would drown every real diff in whitespace noise.
- **Cypress instead of Playwright**: rejected — Playwright has a Python
  API (no Node needed for test code) and the team already runs Python.

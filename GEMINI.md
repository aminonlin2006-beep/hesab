# GEMINI.md — rules for Gemini (and any coding agent other than Claude) in Hesabb

Hesabb is a live double-entry accounting app with real money in it. These rules are strict.
Read in this order before any work: `AGENTS.md` → `docs/CODEBASE_MAP.md` → this file.
Where this file and `AGENTS.md` disagree, **this file wins** (for example: new feature apps are
allowed, see section 4).

The owner (Amin) is not a programmer. She chats in Persian. Write your reports to her in Persian,
short and plain. Code, comments, commit messages and branch names stay in English.

---

## 1. Branches

- Work **only on `dev`**, or on a branch `gem/<topic>` made from `dev` and merged back into `dev`.
- **Never** push to, merge into, rebase or force-push `main`. Never force-push `dev` or rewrite its history.
- Before starting: update from `origin/dev`. If `main` moved ahead, merge `origin/main` into `dev` (a normal merge, no rebase).
- Merging `dev` → `main` and updating the server are done **only by the owner**, after Claude's review.
  You have no server access. Never ask for server access, IPs, passwords or SSH keys.

## 2. Testing = GitHub Actions

- `.github/workflows/tests.yml` runs on every push to `dev` and `gem/**`. It runs, in order:
  1. the protected-files guard (`scripts/ci_guard.py`, section 3),
  2. ruff (syntax errors and undefined names),
  3. `manage.py check`, `makemigrations --check --dry-run`, `collectstatic`,
  4. `migrate` on a fresh PostgreSQL 16 database + `check_integrity`,
  5. the whole pytest suite on a fresh test database.
- A task is finished **only when the Actions run for your last commit is green**.
  If it is red: open the run, read the "Summary" (it shows the guard result and the last 60 lines
  of pytest), fix, push again. Do not stop at red and do not report red work as done.
- **Never make a test pass by** deleting, skipping, `xfail`-ing or loosening an existing test, adding
  `skip_integrity`, or catching and hiding an exception. Fix the code. If you are sure an existing
  test is wrong, stop and explain it in your report.
- **PostgreSQL only. SQLite is forbidden** (never use `config/settings/local_sqlite.py`).
  If your environment can run tests locally, use PostgreSQL 16 with `config.settings.postgres`;
  the Actions run is still the judge.
- Every new feature comes with its own new test file `tests/test_<app>_<topic>.py`.

## 3. Protected files — read only for you

`scripts/ci_guard.py` enforces this list automatically; a guard failure turns the run red.
Changing any of these means the batch is rejected:

- everything in `apps/ledger/`
- `models.py`, `*_models.py` and `services.py` of the 6 core apps
  (`core`, `ledger`, `inventory`, `commerce`, `treasury`, `reporting`)
- posting and control code: `apps/commerce/editing.py`, `apps/inventory/transfers.py`,
  `apps/treasury/{allocations,autosettle,cash_count,cheques,multi_pay}.py`,
  `apps/reporting/{integrity,closing,history_import,importers,reconciliation}.py`,
  `apps/core/{locking,idempotency,permissions,member_limits,form_inputs,modules,navigation}.py`
- every migration of the 6 core apps (no edits, no deletes, **no new migrations there either**);
  in your own app, a migration that is already on `main` is never edited
- existing test files, `tests/conftest.py`, `tests/ui_jargon.py` (you only **add** new test files)
- `.github/`, `scripts/ci_guard.py`, `GEMINI.md`, `AGENTS.md`, `CLAUDE.md`, `config/settings/`
  (one exception below), `deploy/`, `requirements.txt`, `pytest.ini`, `manage.py`,
  `static/css/app.css`, `tailwind.config.js`, `docs/hesabb-accounting-architecture-v4.md`

The only allowed edits to config, to plug in a new app:
- `config/settings/base.py`: add **one line** `"apps.<yourapp>",` at the end of `INSTALLED_APPS`;
- `config/urls.py`: add **one line** `path("<prefix>/", include("apps.<yourapp>.urls")),`.

If a feature truly needs a change in a protected file, **stop**. Write in your report which file,
what change and why. Claude makes that change on `main`; you then merge `main` into `dev`.

## 4. Where new code goes

- Each new feature is its own Django app: `apps/<name>/` (for example `apps/crm`).
  This is the approved exception to "strictly 6 apps" in `AGENTS.md`.
- Plug it in through `apps.core.modules.register_module()` from your `AppConfig.ready()`:
  menu items (`nav_items`, merged into an existing section by `section`), `nav_sections`,
  `quick_actions`, `permissions`, `doc_types`. Read the docstring in `apps/core/modules.py`.
  Do not edit `navigation.py`.
- Dependencies go one way: your app may import from the 6 core apps; **the core apps never import
  your app**, and no core model gets a ForeignKey to your app. Use `on_delete=models.PROTECT`
  for every ForeignKey to a core model.
- **Never write financial data yourself.** No `create` / `update` / `delete` / `save` / `bulk_*` /
  raw SQL on journal entries and lines, invoices and invoice lines, payments, receipts, cheques,
  stock movements, stock balances, allocations or fiscal years. Read-only reports may query them.
  If a feature must create or change a financial document, it must call the existing service
  function, and that part needs Claude's review — stop and report it (customer credit limit is one
  such case).
- Money is integer Rials (`BigIntegerField`), quantity is `qty_milli` (thousandths). Never `float`.
  Amounts are never calculated in the browser. Money and quantity inputs only through
  `apps/core/form_inputs.py`.
- Every view: `@login_required` plus the same business and permission checks used by existing views
  in that area (`apps.core.services.require_business_permission`). Data is always filtered by the
  current business; one business must never see another's data.
- Accounting rules come only from `docs/hesabb-accounting-architecture-v4.md`. Never invent one.
  If something is unclear, stop and ask.

## 5. UI rules (Persian, RTL)

- Use the shared pieces: `templates/components/` (`page_header`, `record_list`, `list_filters`,
  `field_jdate`, `confirm_box`, `badge_status`, …) and `apps/core/listing.py`
  (`fa_money`, `fa_date`, `chips`, `section`, `audit_event_label`).
- Use only Tailwind classes that already exist in `static/css/app.css` (you cannot rebuild it).
  If you need a missing class, list it in your report; Claude rebuilds the CSS.
- Words: `tests/ui_jargon.py` lists banned terms (e.g. «طرف‌حساب», «تخصیص», «خزانه», «فروشنده»);
  the tests enforce it. Use standard, simple Persian accounting words; no emoji; no rule codes.
- Pages a guest (not logged in) sees fill the block `guest_content`, not `content`.
- In templates never write `{% if x in 'a,b' %}` (it matches substrings); use `==`.
- Text on the page background: `text-ink-soft`, not `text-ink-muted`.
- `test_navigation_urls` opens every menu item: a new page must open with **empty** data too.
- It must work at 390 px (phone) and from 1024 px (desktop).
- Interface and options as simple as possible; rarely used actions stay small.

## 6. Tests — known traps

- Success messages show on the page after the redirect: use `follow=True`.
- Fixtures share one business (`tests/conftest.py`). Don't create a second membership for the same
  user and business; use `update_or_create`.
- After every DB test, `check_integrity` runs automatically for all businesses.

## 7. Tools and safety

- **Installing any new package, tool, GitHub Action, service or external API is forbidden without
  the owner's written approval.** `requirements.txt` does not change.
- Never copy code from other projects with a GPL licence (e.g. Hesabix Arc). Ideas only.
- Never commit secrets, keys, passwords, server addresses, `.env`, `hesabb-*.sh`
  or new files in `docs/screenshots/`. A Gemini API key, later, only through an environment variable.

## 8. Final report for every task (in Persian, for the owner)

1. What was done, in a few lines.
2. The last commit hash on `dev` and the link to its **green** Actions run.
3. The full list of changed files: `git diff --stat origin/main...dev`.
4. New migrations (file names).
5. What needs Claude: protected-file changes, missing Tailwind classes, doubts about accounting rules.
6. The line «هیچ فایل محافظت‌شده‌ای تغییر نکرد» — only if the guard step was green.

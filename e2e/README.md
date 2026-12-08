# End-to-end tests (Playwright, real Chromium)

The e2e suite checks the flows that must always work — in a real browser,
over real HTTP — because unit tests cannot see what the user sees. The
share dialog, download toast and combobox bugs of Dec 2026 all passed the
unit suite and failed only in a browser; that is exactly what this suite
is for.

## Running locally

```bash
pip install -r requirements-dev.txt
playwright install chromium        # once; downloads the browser
python manage.py collectstatic --noinput   # once per checkout; the pages
                                           # use hashed static files and
                                           # fail without a manifest
pytest e2e/ -p no:cacheprovider
```

The suite runs against `live_server` (pytest-django) and the test
database. It creates only its own business/user (`فروشگاه تست ای۲ای`,
`e2e_mgr`) and never touches real data. The main suite never collects
this directory (`pytest.ini` has `testpaths = tests`).

## In CI

Not wired yet: `.github/workflows/tests.yml` is guard-protected. The
ready-to-apply diff is in
`docs/tooling/pending-owner-approval/github-workflows-tests.yml.diff` —
it adds an `e2e` job that installs Chromium and runs `pytest e2e/`.
Until the owner approves it, run the suite locally before pushing.

## What is covered (main, 2026-12-08)

- login page renders (username/password/ورود)
- login as manager → dashboard loads with the business name
- new sales invoice page renders («فاکتور فروش جدید»)

## What is NOT covered yet — and why

The ui1 scenarios (in-page share dialog + «کپی متن» toast, «خروجی اکسل»
download toast, combobox search for «اتشی»/«انگور») live on branch
`gem/ui1` and do not exist on the base this branch started from
(`main` at af51bfa). NOTE 2026-12-08 19:39: ui1 has since merged to
`main` (PR #1, merge commit c2b172d) — so the next step is to rebase
`gem/tooling` onto the new `main` and add the ui1 scenarios here right
away, same pattern as `test_invoice_create_page_renders`, against the
staging data the ui1 tests use (invoice 152, party آقای اتشی). Do not
add them on the old base: they would fail for the wrong reason.

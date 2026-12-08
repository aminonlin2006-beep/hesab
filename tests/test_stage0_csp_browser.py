"""Stage 0 hardening real-browser probe (probe 7, 2026-12-08).

The strict CSP rewrite (ADR 0003) moved every x-data factory to
Alpine.data, replaced 17 optional-chaining uses with ternaries, removed
all inline handlers/scripts and swapped the vendored Alpine for the
@alpinejs/csp@3.17.6 build. Static checks cannot prove the app still
works in a real browser — the 3.14.9 CSP build passed every static
check and still failed 11/12 live probe cases. So this test loads the
main forms in headless Chromium against a real dev server and asserts
zero console errors, zero page errors, zero failed requests, and that
the key Alpine components actually initialize and react (add a row,
open the date picker, step the return quantity).

Skipped automatically where Playwright is not installed (CI does not
install it: it is not in requirements.txt).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")

from tests.test_phase5b_forms import _return_env  # noqa: E402
from tests.test_ui1_ci_fixes import _login  # noqa: E402

BASE_URL = "http://127.0.0.1:8124"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _write_settings_shim():
    shim = os.path.join("/tmp", "hesab_stage0_settings.py")
    with open(shim, "w", encoding="utf-8") as f:
        f.write(
            "from config.settings.postgres import *  # noqa: F401,F403\n"
            "STORAGES = {\n"
            '    "default": {'
            '"BACKEND": "django.core.files.storage.FileSystemStorage"},\n'
            '    "staticfiles": {'
            '"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},\n'
            "}\n"
        )
    return shim


def _start_runserver():
    _write_settings_shim()
    env = dict(os.environ)
    env["DJANGO_SETTINGS_MODULE"] = "hesab_stage0_settings"
    env["PYTHONPATH"] = "/tmp:" + env.get("PYTHONPATH", "")
    env["DJANGO_SECRET_KEY"] = "ci-only-not-secret"
    env["DB_NAME"] = "test_hesabb_dev"
    env["DB_USER"] = "hesabb"
    env["DB_PASSWORD"] = "ci-pass"
    env["DB_HOST"] = "127.0.0.1"
    env["DB_PORT"] = "5432"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # Same interpreter as pytest (the venv running the suite), not a
    # hardcoded venv path. (CodeRabbit PR #3.)
    venv_python = sys.executable
    proc = subprocess.Popen(
        [venv_python, os.path.join(REPO, "manage.py"), "runserver",
         "127.0.0.1:8124", "--insecure", "--noreload"],
        cwd=REPO, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(BASE_URL + "/login/", timeout=2) as resp:
                if resp.status == 200:
                    return proc
        except Exception:
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError("runserver did not come up in 30 s")


def _csp_script_src(headers):
    raw = headers.get("content-security-policy", "")
    for part in raw.split(";"):
        if part.strip().startswith("script-src"):
            return part
    return ""


@pytest.mark.django_db(transaction=True)
def test_stage0_csp_forms_in_real_chromium(client, manager_user):
    """Load the CSP-rewritten forms in real Chromium and watch for
    console errors, page errors and failed requests. Prints a JSON
    diagnostic before asserting, so a failure carries its cause."""
    # A posted purchase invoice (via the service, like _return_env) so
    # the return form has a returnable line.
    biz, purch, _item = _return_env(manager_user)
    _login(client, manager_user, biz)
    sessionid = client.cookies["sessionid"].value

    proc = _start_runserver()
    console: list[str] = []
    pageerrors: list[str] = []
    failed: list[dict] = []
    csp_headers: dict[str, str] = {}
    try:
        with playwright_sync.sync_playwright() as pw:
            browser = pw.chromium.launch()
            # Mobile viewport: the bottom nav (quick-sheet button) is
            # hidden at desktop widths (lg:hidden).
            context = browser.new_context(
                viewport={"width": 390, "height": 844})
            page = context.new_page()
            page.on("console", lambda msg: (
                console.append(f"{msg.type}: {msg.text}")
                if msg.type in ("error", "warning") else None
            ))
            page.on("pageerror", lambda err: pageerrors.append(str(err)))
            page.on("response", lambda r: (
                csp_headers.update({r.url: r.headers.get(
                    "content-security-policy", "")})
                if r.url.rstrip("/") == BASE_URL + "/login" else None
            ))
            page.on("requestfailed", lambda req: failed.append(
                {"url": req.url, "error": str(req.failure)}))

            # 1. Login page (guest): CSP header, no errors.
            page.goto(BASE_URL + "/login/", wait_until="networkidle")
            page.wait_for_timeout(500)
            login_csp = csp_headers.get(BASE_URL + "/login/", "")
            diag_login = {
                "alpine": page.evaluate("typeof window.Alpine"),
                "htmx": page.evaluate("typeof window.htmx"),
                "csp_header_present": bool(login_csp),
                "csp_script_src": _csp_script_src(
                    {"content-security-policy": login_csp}),
            }

            context.add_cookies(
                [{"name": "sessionid", "value": sessionid,
                  "domain": "127.0.0.1", "path": "/"}]
            )

            # 2. Dashboard (hesabbShell + bottom nav): the quick-sheet
            # button must open the section sheet.
            page.goto(BASE_URL + "/", wait_until="networkidle")
            page.wait_for_timeout(500)
            page.locator("button[aria-label='ثبت سند جدید']").click()
            page.wait_for_timeout(300)
            diag_dash = {
                "shell": page.evaluate(
                    "!!document.querySelector('[x-data=\"hesabbShell()\"]')"),
                "sheet_opens": page.evaluate(
                    "!!document.querySelector('div[x-show=\"sheetOpen\"]:not([style*=\"display: none\"])')"),
            }

            # 3. Invoice form: rows render, addRow adds one, date
            # picker opens, qty stepper reacts.
            page.goto(BASE_URL + "/commerce/invoices/new/",
                      wait_until="networkidle")
            page.wait_for_timeout(500)
            diag_invoice = {
                "rows_before": page.evaluate(
                    "document.querySelectorAll('input[name=\"line_item\"]').length"),
            }
            page.locator("button", has_text="افزودن کالا یا خدمت").click()
            page.wait_for_timeout(300)
            diag_invoice["rows_after_add"] = page.evaluate(
                "document.querySelectorAll('input[name=\"line_item\"]').length")
            page.locator("button[aria-label='باز کردن تقویم']").first.click()
            page.wait_for_timeout(300)
            diag_invoice["calendar_open"] = page.evaluate(
                "!!document.querySelector('[role=\"dialog\"][aria-label=\"تقویم\"]:not([style*=\"display: none\"])')")
            diag_invoice["calendar_title"] = page.evaluate(
                "(document.querySelector('[role=\"dialog\"] span') || {}).textContent || ''")

            # 4. Tx form, 5. multi-pay, 6. journal entry, 7. opening.
            page.goto(BASE_URL + "/treasury/transactions/new/",
                      wait_until="networkidle")
            page.wait_for_timeout(500)
            diag_tx = {"form": page.evaluate(
                "!!document.querySelector('form')")}
            page.goto(BASE_URL + "/treasury/multi/",
                      wait_until="networkidle")
            page.wait_for_timeout(500)
            diag_multi = {"rows": page.evaluate(
                "document.querySelectorAll('input[name=\"row_amount\"]').length")}
            page.goto(BASE_URL + "/ledger/entries/new/",
                      wait_until="networkidle")
            page.wait_for_timeout(500)
            diag_entry = {"rows": page.evaluate(
                "document.querySelectorAll('select[name=\"line_account\"]').length")}
            page.goto(BASE_URL + "/treasury/opening/",
                      wait_until="networkidle")
            page.wait_for_timeout(500)
            diag_opening = {"rows": page.evaluate(
                "document.querySelectorAll('input[name=\"line_amount\"]').length")}

            # 8. Return form: step buttons change the qty.
            page.goto(BASE_URL + f"/commerce/invoices/{purch.id}/return/",
                      wait_until="networkidle")
            page.wait_for_timeout(500)
            qty = page.locator("input[name='return_qty']").first
            before = qty.input_value()
            page.locator("button[aria-label='افزودن']").first.click()
            page.wait_for_timeout(300)
            after_add = qty.input_value()
            page.locator("button", has_text="همه").first.click()
            page.wait_for_timeout(300)
            after_all = qty.input_value()
            diag_return = {"before": before, "after_add": after_add,
                           "after_all": after_all}
            context.close()
            browser.close()
    finally:
        proc.kill()

    diag = {
        "login": diag_login,
        "dashboard": diag_dash,
        "invoice": diag_invoice,
        "tx": diag_tx,
        "multi": diag_multi,
        "entry": diag_entry,
        "opening": diag_opening,
        "return": diag_return,
        "console_errors": console,
        "pageerrors": pageerrors,
        "failed_requests": failed,
    }
    print("\nCSP-BROWSER DIAG " + json.dumps(diag, ensure_ascii=False))

    assert diag_login["alpine"] == "object", "Alpine did not load"
    assert diag_login["htmx"] == "object", "htmx did not load"
    assert diag_login["csp_header_present"], "no CSP header on login page"
    script_src = diag_login["csp_script_src"]
    assert "unsafe-inline" not in script_src, script_src
    assert "unsafe-eval" not in script_src, script_src
    assert diag_dash["shell"], "hesabbShell x-data missing on dashboard"
    assert diag_dash["sheet_opens"], "quick sheet did not open (hesabbShell broken)"
    assert diag_invoice["rows_before"] >= 1, "invoice rows did not render"
    assert diag_invoice["rows_after_add"] == diag_invoice["rows_before"] + 1, (
        "addRow did not add a row")
    assert diag_invoice["calendar_open"], "date picker did not open"
    assert diag_multi["rows"] >= 1, "multi-pay rows did not render"
    assert diag_entry["rows"] >= 1, "journal rows did not render"
    assert diag_opening["rows"] >= 1, "opening rows did not render"
    assert diag_return["after_add"] != diag_return["before"], (
        "return stepper did not change qty")
    assert diag_return["after_all"] != diag_return["before"], (
        "'همه' did not set the qty")
    assert not console, f"console errors: {console}"
    assert not pageerrors, f"page errors: {pageerrors}"
    assert not failed, f"failed requests: {failed}"

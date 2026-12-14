"""Round 5 real-browser repro (2026-12-08).

The 21:33 staging re-test of the principled fix (ADR 0002) reported:
clicking «خروجی اکسل» on /reporting/sales-purchase/ downloads the file
but the «فایل دانلود شد.» toast NEVER appears in 15 s — while the same
click -> fetch -> toast path passes in the node stub harness AND in
jsdom with the real rendered page + the real htmx/Alpine. The server
side is also proven (the view returns real xlsx, no X-Requested-With
special-casing). So the failure, if it is in our code at all, only
shows in a real browser against a real server — this test runs exactly
that, locally: a real Django dev server (runserver --insecure, so it
serves the collected static files — pytest-django's live_server does
NOT serve /static/, which made the first variant of this test fail
artifactually with every script 404) + headless Chromium (Playwright),
capturing console errors, page errors and the network log.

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

from tests.test_phase5b_forms import _cash_env, _post_cash  # noqa: E402
from tests.test_ui1_ci_fixes import _login  # noqa: E402

BASE_URL = "http://127.0.0.1:8123"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _write_settings_shim():
    """runserver cannot serve ManifestStaticFilesStorage hashed names:
    its static view resolves through the finders (source static/),
    where only the unhashed files exist. This shim (in /tmp, never in
    the repo) keeps every postgres setting and only swaps the static
    storage for the plain one, so {% static %} renders unhashed names
    the dev server can serve. No app file is touched."""
    shim = os.path.join("/tmp", "hesab_round5_settings.py")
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
    """Real dev server against the pytest test database, serving static
    files. Returns the Popen handle."""
    _write_settings_shim()
    env = dict(os.environ)
    env["DJANGO_SETTINGS_MODULE"] = "hesab_round5_settings"
    env["PYTHONPATH"] = "/tmp:" + env.get("PYTHONPATH", "")
    env["DJANGO_SECRET_KEY"] = "ci-only-not-secret"
    # Review 2026-12-14 (M-H30): the live test database of this run, not
    # one machine's fixed names and password.
    from django.db import connection

    db = connection.settings_dict
    env["DB_NAME"] = db["NAME"]
    env["DB_USER"] = db.get("USER") or ""
    env["DB_PASSWORD"] = db.get("PASSWORD") or ""
    env["DB_HOST"] = db.get("HOST") or "127.0.0.1"
    env["DB_PORT"] = str(db.get("PORT") or "5432")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    venv_python = sys.executable
    proc = subprocess.Popen(
        [venv_python, os.path.join(REPO, "manage.py"), "runserver",
         "127.0.0.1:8123", "--insecure", "--noreload"],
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


@pytest.mark.django_db(transaction=True)
def test_export_toast_in_real_chromium(client, manager_user):
    """Click «خروجی اکسل» in real Chromium against the real server and
    watch for the sticky toast for 15 s, exactly like the staging
    re-test. Prints a JSON diagnostic (console, page errors, network,
    toast samples) before asserting, so a failure carries its cause."""
    biz, customer, service, cash, bank = _cash_env(manager_user)
    _post_cash(client, customer, service, mode="cash", account=cash, action="post")
    _login(client, manager_user, biz)
    sessionid = client.cookies["sessionid"].value

    proc = _start_runserver()
    console: list[str] = []
    pageerrors: list[str] = []
    network: list[dict] = []
    try:
        with playwright_sync.sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(accept_downloads=True)
            context.add_cookies(
                [{"name": "sessionid", "value": sessionid,
                  "domain": "127.0.0.1", "path": "/"}]
            )
            page = context.new_page()
            page.on("console", lambda msg: console.append(f"{msg.type}: {msg.text}"))
            page.on("pageerror", lambda err: pageerrors.append(str(err)))
            page.on("response", lambda resp: network.append(
                {"url": resp.url, "status": resp.status}
            ))
            page.on("requestfailed", lambda req: network.append(
                {"url": req.url, "status": "FAILED", "error": str(req.failure)}
            ))

            page.goto(BASE_URL + "/reporting/sales-purchase/",
                      wait_until="networkidle")
            page.wait_for_timeout(500)

            diag = {
                "js_executed": page.evaluate("typeof window.hesabbToast"),
                "submit_guard": page.evaluate("window.hesabbSubmitGuard === true"),
                "htmx_loaded": page.evaluate("typeof window.htmx"),
                "alpine_loaded": page.evaluate("typeof window.Alpine"),
                "leaked_comment_visible": page.evaluate(
                    "document.body.innerText.includes('htmx request deadline')"
                ),
                "export_link_present": page.evaluate(
                    "!!document.querySelector('a[data-download]')"
                ),
            }

            link = page.locator("a[data-download]", has_text="خروجی اکسل")
            link.click()
            samples = []
            first_seen = None
            t0 = time.monotonic()
            while time.monotonic() - t0 < 15:
                page.wait_for_timeout(500)
                elapsed = round(time.monotonic() - t0, 1)
                visible = page.evaluate(
                    "document.body.innerText.includes('فایل دانلود شد.')"
                )
                label = page.evaluate(
                    "(document.querySelector('a[data-download]') || {}).textContent || ''"
                )
                samples.append({"t": elapsed, "toast": visible,
                                "label": label.strip()[:40]})
                if visible and first_seen is None:
                    first_seen = elapsed
            diag["first_toast_at_s"] = first_seen
            diag["samples"] = samples
            diag["console"] = console
            diag["pageerrors"] = pageerrors
            diag["network"] = [n for n in network
                               if "export=xlsx" in n["url"]
                               or "hesabb_forms" in n["url"]
                               or "htmx.min" in n["url"]
                               or "alpine.min" in n["url"]
                               or n.get("status") in ("FAILED", 404, 500)]
            context.close()
            browser.close()
    finally:
        proc.kill()

    print("\nREAL-BROWSER DIAG " + json.dumps(diag, ensure_ascii=False))
    assert diag["js_executed"] == "function", "hesabb_forms.js did not execute"
    assert diag["submit_guard"] is True, "submit guard not set"
    assert first_seen is not None, (
        "toast never appeared in 15 s (staging A FAIL reproduced)"
    )

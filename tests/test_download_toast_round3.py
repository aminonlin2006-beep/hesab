"""Regression tests, round 3 (2026-12-08) — download toast + htmx feedback.

Round 3 cause (proven by the diagnosis in
~/workspace/download-toast-diagnosis-20261208.md and reproduced here):
the download toast was wired AFTER a.click() on the blob link. In a real
browser a.click() can throw (download policy / automation profile); the
outer .catch swallowed the throw and finish(false) restored silently, so
the toast never fired — exactly the 20:04 staging re-test (fetch 200,
8,088 bytes, button restored, no toast). Verified with the new harness:
against the round-2 JS, link-ok-throw-click yields no toast at all and
no fallback navigation; against the round-3 JS it toasts and falls back
to navigation.

Fix: the toast fires as soon as the file arrives (before the click);
a.click() and URL.createObjectURL each have their own try/catch with a
plain-navigation fallback; failures are logged (console + Sentry when
wired) instead of swallowed. A 30s watchdog toasts an error if the
fetch never settles (the 10s fallback stays silent — the round-1
slow-fetch test pins that).

htmx: the same round found two silent/stuck htmx controls — «بررسی
دوباره» (hx-get button, no feedback at all) and the audit filter form
(busied by the submit handler, never restored). The JS now listens for
htmx:beforeRequest / afterRequest / responseError / sendError.

Coverage note: the round-2 test changes lived in
tests/download_toast_harness.js and tests/test_ui1_download_toast.py,
which are protected (existing tests may not change), so both files were
reverted to main (c2b172d) byte-for-byte and every round-2 test is
carried over into THIS file, run against the new round-3 harness.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from django.conf import settings

JS_PATH = Path(settings.BASE_DIR) / "static" / "js" / "hesabb_forms.js"
HARNESS_PATH = Path(settings.BASE_DIR) / "tests" / "download_toast_r3_harness.js"


def _js() -> str:
    return JS_PATH.read_text(encoding="utf-8")


def _harness(scenario: str) -> dict:
    proc = subprocess.run(
        ["node", str(HARNESS_PATH), scenario, str(JS_PATH)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ------------------------------------------------------------------ carried over from round 2


def test_download_toast_stays_visible_after_15s():
    """Round 2: the toast fired but auto-dismissed after 4s, while the
    browser test looked back after a 10–15s wait — so it was already
    gone (reproduced with the real page HTML + real JS: visible
    ~0.5–4.5s, gone by 5s). The download toast is sticky now: still
    on screen after a 15s wait."""
    res = _harness("link-ok-sticky")
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["toastsVisible"] == ["فایل دانلود شد."]


def test_repeated_downloads_show_a_single_toast():
    """A second download past the 8s dedupe fires a fresh toast, which
    REPLACES the still-visible first one instead of stacking next to
    it — so the screen never accumulates download toasts."""
    res = _harness("double-download-late")
    assert res["fetchCalls"] == 2
    assert res["toasts"] == ["فایل دانلود شد.", "فایل دانلود شد."]
    assert res["toastsVisible"] == ["فایل دانلود شد."]
    assert res["downloads"] == ["sales_purchase.xlsx", "sales_purchase.xlsx"]


def test_download_toast_is_sticky_but_other_toasts_still_dismiss():
    """Only the download-success toast is sticky (both call sites: the
    fetch path and the focus fallback); every other toast keeps the 4s
    auto-dismiss."""
    src = _js()
    assert src.count("hesabbToast(DOWNLOAD_DONE_MSG, 'success', { sticky: true })") == 2
    assert "window.setTimeout(dismiss, 4000)" in src
    assert "opts.sticky" in src


# ------------------------------------------------------------------ round 3: thrown blob-link click


def test_link_download_still_works_via_new_harness():
    """Sanity: the new harness drives the happy path exactly like the
    old one — one toast, one file, no fallback navigation."""
    res = _harness("link-ok")
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["fetchCalls"] == 1
    assert res["downloads"] == ["sales_purchase.xlsx"]
    assert res["locationAssigns"] == []
    assert res["busy"] is None
    assert res["labelRestored"] is True
    assert res["prevented"] is True


def test_thrown_anchor_click_still_toasts_and_falls_back_to_navigation():
    """The 20:04 failure, reproduced: a.click() on the blob link throws
    in the real browser. The toast must already have fired (it is wired
    to the file arriving, not to the click), and the download must fall
    back to navigating to the blob URL. Against the round-2 JS this
    scenario yields no toast and no navigation at all."""
    res = _harness("link-ok-throw-click")
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["toastsVisible"] == ["فایل دانلود شد."]
    assert res["fetchCalls"] == 1
    assert res["downloads"] == []  # the click threw: no anchor download
    assert len(res["locationAssigns"]) == 1
    assert res["locationAssigns"][0].startswith("blob:")
    assert res["busy"] is None
    assert res["labelRestored"] is True


def test_thrown_create_object_url_still_toasts_and_navigates_to_export():
    """Same failure mode one step earlier: URL.createObjectURL throws.
    The toast must already have fired, and the fallback navigates to
    the export URL itself, so the browser still downloads the file."""
    res = _harness("link-ok-throw-createobjecturl")
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["fetchCalls"] == 1
    assert res["downloads"] == []
    assert res["locationAssigns"] == ["https://example.test/reporting/sales-purchase/?export=xlsx"]
    assert res["busy"] is None
    assert res["labelRestored"] is True


def test_download_toast_fires_before_the_anchor_click():
    """Structural guard for the round-3 fix: the success toast call
    must come before a.click() in the source, so no throw in the
    download trigger can ever swallow it again."""
    src = _js()
    assert src.count("finish(true)") == 1
    assert src.count("          a.click();") == 1
    assert src.index("finish(true)") < src.index("          a.click();")
    assert "window.location.assign(objUrl)" in src
    assert "window.location.assign(url)" in src


def test_download_failures_are_logged_not_swallowed():
    """No more silent catch: failures are logged to the console and
    captured in GlitchTip when Sentry is wired, and a download that
    never settles gets an error toast from the watchdog."""
    src = _js()
    assert "console.error" in src
    assert "window.Sentry" in src
    assert "captureException" in src
    assert src.count("دانلود انجام نشد؛ دوباره تلاش کنید.") == 1
    assert "DOWNLOAD_ERROR_MSG" in src
    assert "downloadWatchdog" in src
    assert ", 30000)" in src


# ------------------------------------------------------------------ round 3: htmx feedback


def test_htmx_button_gets_busy_feedback_and_restores():
    """«بررسی دوباره» (hx-get button) was completely silent: no busy,
    no indicator, no disabled state. beforeRequest must busy it and
    afterRequest must restore it."""
    res = _harness("htmx-button-ok")
    assert res["afterBeforeRequest"]["disabled"] is True
    assert res["afterBeforeRequest"]["busyLabel"] is True
    assert res["disabled"] is False
    assert res["labelRestored"] is True
    assert res["toasts"] == []


def test_htmx_button_error_restores_and_toasts():
    """A failed htmx request used to fail silently with the button
    stuck busy. It must restore and tell the user."""
    res = _harness("htmx-button-error")
    assert res["afterBeforeRequest"]["disabled"] is True
    assert res["disabled"] is False
    assert res["labelRestored"] is True
    assert res["toasts"] == ["اتصال برقرار نیست؛ دوباره امتحان کنید"]


def test_htmx_form_filter_does_not_stick_after_swap():
    """The audit filter form was busied by the submit handler and never
    restored (stuck on «در حال بارگذاری…» until a page reload).
    htmx:afterRequest must restore it."""
    res = _harness("htmx-form-ok")
    assert res["afterSubmit"]["disabled"] is True
    assert res["afterSubmit"]["busy"] == "true"
    assert res["disabled"] is False
    assert res["labelRestored"] is True
    assert res["busy"] is None
    assert res["toasts"] == []


def test_htmx_listeners_cover_request_lifecycle():
    """Structural guard: the JS listens for htmx's own lifecycle, so
    any hx-* action — not just the two fixed here — gets feedback."""
    src = _js()
    for evt in ["htmx:beforeRequest", "htmx:afterRequest", "htmx:responseError", "htmx:sendError"]:
        assert evt in src

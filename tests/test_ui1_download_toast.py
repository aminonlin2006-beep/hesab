"""Regression tests for the download toast (ui1 staging failure, 2026-12-08).

Root cause (proven by the staging re-test + the node harness below): the
only toast call site for downloads was the window-focus handler, and
navigating to an attachment does NOT blur the window in Chrome — so the
button restored silently via the 10s fallback and the toast never appeared.
The fix fetches the file instead of navigating: a 2xx non-HTML response
proves the server handed the file over, so the toast fires once then.
Anything else (network error, error status, an HTML login/error page)
restores silently with no toast. The focus handler stays as a fallback
for downloads that bypass fetch (modified click, target=_blank).

The node harness (tests/download_toast_harness.js) runs the REAL
static/js/hesabb_forms.js against a stub DOM and drives the download
paths — it is the reproduction: against the pre-fix JS, link-ok yields
no toast at all (verified manually during the fix; the pre-fix file has
no fetch path, so the harness reports no fetch issued).

Round 2 (2026-12-08): the fetch path worked — the toast fired — but it
auto-dismissed after 4s while the cloud-browser test looked back after
a 10–15s wait, so it was already gone. Reproduced with the real page
HTML + real JS in jsdom (see /tmp/toast-repro/repro_real_page.js, kept
out of the repo): with the real response headers/body, the click is
intercepted, fetch fires once, the file downloads, and the toast is
visible ~0.5–4.5s after the click and gone by 5s. The server side was
also verified end-to-end (200, xlsx content type, attachment
disposition, real bytes at the click moment in the nginx log), and no
interceptor exists (no hx-boost on the link, no target, the service
worker only caches /static/, no X-Requested-With handling server-side).
So the download toast is sticky now: it stays until dismissed, and a
repeat download replaces the still-visible one instead of stacking.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from django.conf import settings
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env
from tests.test_phase5c_lists import _sale

JS_PATH = Path(settings.BASE_DIR) / "static" / "js" / "hesabb_forms.js"
HARNESS_PATH = Path(settings.BASE_DIR) / "tests" / "download_toast_harness.js"


def _login(client, user, biz):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()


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


# ------------------------------------------------------------------ JS syntax + wiring


def test_js_syntax_ok():
    proc = subprocess.run(["node", "--check", str(JS_PATH)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_download_toast_text_lives_in_one_constant():
    """The toast text appears exactly once in the source (the
    DOWNLOAD_DONE_MSG constant), used by both the fetch-success path
    and the focus-restore fallback — so a download can toast at most
    once per action (plus the 8s dedupe in hesabbToast)."""
    src = _js()
    assert src.count("فایل دانلود شد.") == 1
    assert "DOWNLOAD_DONE_MSG" in src
    assert src.count("hesabbToast(DOWNLOAD_DONE_MSG") == 2


def test_downloads_are_fetched_not_navigated():
    """Both download entry points (submit of a data-download form and
    click on a data-download link) go through downloadViaFetch, and the
    native navigation is prevented. The 10s fallback still exists and
    restores silently (no toast inside it)."""
    src = _js()
    assert "downloadViaFetch" in src
    assert "downloadViaFetch(form.action" in src
    assert "downloadViaFetch(link.href" in src
    assert src.count("setTimeout(function () { restoreForm(form); }, 10000)") == 1
    assert src.count("setTimeout(function () { restoreLink(link); }, 10000)") == 1
    # An HTML response (login redirect / server error page) is a failed
    # download, not a file: it must not toast.
    assert "text/html" in src
    assert "content-disposition" in src


def test_combobox_opens_dropdown_while_searching():
    """The «در حال جست‌وجو…» empty state lives inside the dropdown, and
    the dropdown only opened after results arrived — so on a fresh
    search the indicator was never visible (staging re-test 2026-12-08:
    never seen in snapshots or an 8s wait). lookup() now opens the
    dropdown when the search starts."""
    src = _js()
    lookup = src[src.index("async lookup(url, state, extra)"):]
    lookup = lookup[: lookup.index("},\n      move(state, delta)")]
    assert "state.searching = true;" in lookup
    assert "state.open = true;" in lookup
    assert lookup.index("state.open = true;") > lookup.index("state.searching = true;")


# ------------------------------------------------------------------ harness: behaviour


def test_link_download_toasts_once_on_success():
    res = _harness("link-ok")
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["fetchCalls"] == 1
    assert res["downloads"] == ["sales_purchase.xlsx"]
    assert res["busy"] is None
    assert res["labelRestored"] is True
    assert res["prevented"] is True


@pytest.mark.parametrize("scenario", ["link-404", "link-html", "link-error"])
def test_link_download_never_toasts_on_failure(scenario):
    """No toast when the download request itself failed: error status,
    an HTML page (login redirect / error page), or a network error.
    The button still restores."""
    res = _harness(scenario)
    assert res["toasts"] == []
    assert res["downloads"] == []
    assert res["busy"] is None
    assert res["labelRestored"] is True


def test_form_download_toasts_once_on_success():
    res = _harness("form-ok")
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["fetchCalls"] == 1
    assert res["downloads"] == ["hesabb-backup.zip"]
    assert res["busy"] is None
    assert res["labelRestored"] is True
    assert res["prevented"] is True


def test_focus_fallback_still_toasts():
    """The focus handler stays as the fallback for downloads that
    bypass fetch: a busy download restored by a focus event still
    toasts exactly once."""
    res = _harness("focus-fallback")
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["busy"] is None


def test_double_click_downloads_once():
    res = _harness("double-click")
    assert res["fetchCalls"] == 1
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["downloads"] == ["sales_purchase.xlsx"]


def test_slow_download_toasts_when_file_arrives():
    """The 10s fallback restores silently (no toast yet), but when the
    file finally arrives the toast still fires once."""
    res = _harness("slow-fetch")
    assert res["afterFallback"]["toasts"] == []
    assert res["toasts"] == ["فایل دانلود شد."]
    assert res["downloads"] == ["sales_purchase.xlsx"]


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


# ------------------------------------------------------------------ endpoints: fetch receives a real file


@pytest.mark.django_db
def test_sales_purchase_export_returns_xlsx_attachment(client, manager_user):
    """The fetch in downloadViaFetch must receive a real xlsx file, not
    an HTML page: 200, xlsx content type, attachment disposition."""
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.get(
        reverse("reporting:sales_purchase"),
        {"kind": "sales", "export": "xlsx"},
    )
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert resp["Content-Disposition"] == 'attachment; filename="sales_purchase.xlsx"'
    assert len(resp.content) > 0


@pytest.mark.django_db
def test_party_statement_export_returns_xlsx_attachment(client, manager_user):
    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    _sale(biz, customer, service, manager_user)
    _login(client, manager_user, biz)
    resp = client.get(
        reverse("reporting:parties"),
        {"section": "statement", "party_id": customer.id, "export": "xlsx"},
    )
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert resp["Content-Disposition"].startswith("attachment;")
    assert len(resp.content) > 0


@pytest.mark.django_db
def test_import_and_history_templates_return_xlsx_attachments(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    for url_name, params in [
        ("reporting:import_template", {"type": "items"}),
        ("reporting:history_template", {}),
    ]:
        resp = client.get(reverse(url_name), params)
        assert resp.status_code == 200, url_name
        assert "spreadsheetml.sheet" in resp["Content-Type"], url_name
        assert resp["Content-Disposition"].startswith("attachment;"), url_name
        assert len(resp.content) > 0


@pytest.mark.django_db
def test_portable_export_post_returns_zip_attachment(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.post(reverse("reporting:portable_export"), {})
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/zip"
    assert resp["Content-Disposition"] == f'attachment; filename="hesabb_export_{biz.id}.zip"'
    assert len(resp.content) > 0

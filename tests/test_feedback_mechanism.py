"""ADR 0002 (2026-12-08) — one request-feedback mechanism for all async
actions. The principled fix for the app-wide stuck-button problem.

The 2026-12-08 diagnosis proved the failure mode: the «بررسی دوباره»
hx-get never reached the server and htmx fired NO event for it, so every
restore path (afterRequest / responseError / sendError) never ran and the
button stayed busy until a page reload. The vendored htmx 2.0.10
confirms it: issueRequest calls XMLHttpRequest.send() outside any
try/catch, and htmx:afterRequest fires only from onload / onerror /
onabort / ontimeout. A 30 s watchdog timer was proposed and rejected by
the owner as a patch on the defect; this round replaces it with the
standard pattern instead:

- htmx: the framework owns the deadline and the pending state —
  <meta name="htmx-config" content='{"timeout": 30000}'> in base.html
  (a hung request settles as htmx:timeout), hx-indicator spinners and
  hx-disabled-elt on the two hx-* elements.
- fetch: one wrapper, hesabbFetch(url, opts), with an AbortController
  deadline (30 s, 60 s for downloads) — the only place a raw fetch()
  is issued, so every fetch promise settles and every caller's
  finally runs.
- last resort: a single window.onerror hook restores exactly the
  elements this mechanism marked busy, for the one case htmx fires no
  event for (a synchronous send() throw). It stays silent when nothing
  is pending.

The round-1/2/3 download behaviour (sticky toast, 10 s silent
fallback, 30 s watchdog, silent restore on 404/HTML/network error) is
pinned by the earlier test files and is NOT re-asserted here — this
file only pins the new mechanism. It runs against
tests/feedback_mechanism_harness.js (a copy of the round-3 harness
with classList support, the selectors the error hook queries, and a
signal-aware fetch stub).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from django.conf import settings

JS_PATH = Path(settings.BASE_DIR) / "static" / "js" / "hesabb_forms.js"
HARNESS_PATH = Path(settings.BASE_DIR) / "tests" / "feedback_mechanism_harness.js"
BASE_HTML = Path(settings.BASE_DIR) / "templates" / "base.html"
INVOICE_DETAIL = Path(settings.BASE_DIR) / "templates" / "commerce" / "invoice_detail.html"
AUDIT_LIST = Path(settings.BASE_DIR) / "templates" / "core" / "audit_list.html"
ADR_PATH = Path(settings.BASE_DIR) / "docs" / "adr" / "0002-single-request-feedback-mechanism.md"

NET_ERROR = "اتصال برقرار نیست؛ دوباره امتحان کنید"
DOWNLOAD_ERROR = "دانلود انجام نشد؛ دوباره تلاش کنید."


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


# ------------------------------------------------------------------ htmx settle


def test_htmx_timeout_restores_and_toasts():
    """A hung htmx request used to stay busy forever: nothing fired.
    With htmx.config.timeout = 30 s (base.html) it settles as
    htmx:timeout — same restore + error toast as any other failure."""
    res = _harness("htmx-timeout")
    assert res["afterBeforeRequest"]["disabled"] is True
    assert res["afterBeforeRequest"]["busyLabel"] is True
    assert res["disabled"] is False
    assert res["labelRestored"] is True
    assert res["toasts"] == [NET_ERROR]


def test_htmx_send_error_restores_and_toasts():
    """A transport failure (htmx:sendError) restores the button and
    tells the user instead of sticking busy silently."""
    res = _harness("htmx-send-error")
    assert res["afterBeforeRequest"]["disabled"] is True
    assert res["disabled"] is False
    assert res["labelRestored"] is True
    assert res["toasts"] == [NET_ERROR]


def test_window_error_restores_pending_button_and_toasts():
    """The one case htmx fires no event for: a synchronous
    XMLHttpRequest.send() throw leaves no afterRequest / responseError
    / sendError. The global window.onerror hook must restore the
    pending button and toast, so even that case cannot stick."""
    res = _harness("htmx-window-error")
    assert res["disabled"] is False
    assert res["labelRestored"] is True
    assert res["toasts"] == [NET_ERROR]


def test_window_error_quiet_when_nothing_pending():
    """The error hook must act only when a request is actually
    pending — an unrelated uncaught error must not toast."""
    res = _harness("htmx-window-error-quiet")
    assert res["toasts"] == []
    assert res["disabled"] is False
    assert res["labelRestored"] is True


# ------------------------------------------------------------------ framework indicator


def test_button_with_declared_indicator_keeps_label():
    """A button with a declared .htmx-indicator child shows the
    framework's spinner while the request runs — the label must not
    be swapped over it (the swap would destroy the spinner)."""
    res = _harness("htmx-button-indicator")
    assert res["afterBeforeRequest"]["disabled"] is True
    assert res["afterBeforeRequest"]["labelSwapped"] is False
    assert res["disabled"] is False
    assert res["labelRestored"] is True
    assert res["toasts"] == []


def test_form_submit_with_declared_indicator_keeps_label():
    """Same as above for the audit filter form: the submit handler
    must also skip the label swap on a submit button that carries a
    declared indicator."""
    res = _harness("htmx-form-indicator")
    assert res["afterSubmit"]["disabled"] is True
    assert res["afterSubmit"]["busy"] == "true"
    assert res["afterSubmit"]["labelSwapped"] is False
    assert res["disabled"] is False
    assert res["labelRestored"] is True
    assert res["busy"] is None
    assert res["toasts"] == []


# ------------------------------------------------------------------ fetch deadline


def test_download_abort_settles_without_second_toast():
    """A download fetch that never settles is aborted by hesabbFetch's
    60 s AbortController deadline. The rejection must settle through
    the existing .catch — no second toast on top of the watchdog's
    one, no unhandled rejection, button restored."""
    res = _harness("download-abort")
    assert res["aborted"] is True
    assert res["afterWatchdog"]["toasts"] == [DOWNLOAD_ERROR]
    assert res["toasts"] == [DOWNLOAD_ERROR]
    assert res["downloads"] == []
    assert res["busy"] is None
    assert res["labelRestored"] is True
    assert res["fetchCalls"] == 1


# ------------------------------------------------------------------ structural


def test_htmx_config_timeout_meta_in_base():
    """The deadline lives in base.html as htmx config, so the
    framework enforces it on every htmx request."""
    html = BASE_HTML.read_text(encoding="utf-8")
    assert 'name="htmx-config"' in html
    assert '"timeout": 30000' in html


def test_templates_declare_indicator_and_disabled_elt():
    """Both hx-* actions declare their busy state to the framework:
    the preflight button disables itself (hx-disabled-elt="this")
    and the audit form disables its submit button by id; each
    carries an .htmx-indicator spinner child."""
    inv = INVOICE_DETAIL.read_text(encoding="utf-8")
    assert 'hx-disabled-elt="this"' in inv
    assert 'class="htmx-indicator"' in inv
    audit = AUDIT_LIST.read_text(encoding="utf-8")
    assert 'hx-disabled-elt="#audit-filter-submit"' in audit
    assert 'id="audit-filter-submit"' in audit
    assert 'class="htmx-indicator"' in audit


def test_single_raw_fetch_call_site():
    """hesabbFetch is the only place a raw fetch() is issued: every
    fetch goes through the wrapper, so every fetch has a deadline.
    (Full-line // comments are stripped before counting; the two
    comment mentions of fetch() in the wrapper's own docblock must
    not count as call sites.)"""
    src = _js()
    code_lines = [ln for ln in src.splitlines() if not ln.strip().startswith("//")]
    calls = [ln for ln in code_lines if re.search(r"\bfetch\s*\(", ln)]
    assert len(calls) == 1
    assert "return fetch(url, request)" in calls[0]


def test_all_fetch_call_sites_use_wrapper():
    """All six former raw fetch() call sites route through
    hesabbFetch: the download, the last-price hint, the invoice
    preview, the combobox lookup, the quick-add post, and the
    transaction-form party search."""
    src = _js()
    assert src.count("hesabbFetch(") == 7  # 1 definition + 6 call sites
    assert "hesabbFetch(url, opts)" in src  # downloadViaFetch
    assert "hesabbFetch(cfg.lastPriceUrl" in src
    assert "hesabbFetch(cfg.previewUrl" in src
    assert "hesabbFetch(url + " in src  # combobox lookup
    assert "hesabbFetch(url, { method: 'POST', body: body" in src  # quickPost
    assert "hesabbFetch(cfg.partyUrl" in src


def test_timeout_and_error_hook_wired():
    """The three settle guarantees are present in the source: the
    htmx:timeout listener, the window.onerror hook, and the
    AbortController deadline in the fetch wrapper."""
    src = _js()
    assert "htmx:timeout" in src
    assert "window.addEventListener('error'" in src
    assert "AbortController" in src
    assert "FETCH_TIMEOUT_MS" in src
    assert "DOWNLOAD_TIMEOUT_MS" in src
    assert "hasHtmxIndicator" in src


def test_adr_documents_the_mechanism():
    """The design is written down (ADR 0002), not just in code."""
    assert ADR_PATH.exists()
    text = ADR_PATH.read_text(encoding="utf-8")
    assert "htmx-config" in text
    assert '"timeout": 30000' in text
    assert "hesabbFetch" in text
    assert "hx-disabled-elt" in text

"""Round 5 diagnosis + regression tests (2026-12-08).

Two defects from the 21:33 real-browser re-test of the principled fix
(ADR 0002, commit 95b68f0):

A. The Excel export toast never appears on /reporting/sales-purchase/:
   clicking «خروجی اکسل» downloads the file but no «فایل دانلود شد.»
   toast shows in 15 s. The round-3 re-test DID show the sticky toast
   on this same link, so this is a regression from the principled
   rework — or from something the rework exposed. These tests pin the
   server-side half of the path: the export link must carry
   data-download (the hook the single download mechanism listens for)
   and the page must load hesabb_forms.js. The client half is pinned
   by tests/test_feedback_mechanism.py (jsdom-style harness).

B. A template comment leaks as visible text at the top of every page:
   "{# .htmx request deadline (ADR 0002): ... #}" from base.html.
   These tests pin that no page renders that text.
"""

from __future__ import annotations

import re

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env
from tests.test_ui1_ci_fixes import _login

LEAKED_SNIPPETS = (
    "htmx request deadline",
    "so no button can stay busy forever",
    "htmx:timeout / afterRequest",
)


def _sales_purchase_html(client, manager_user) -> str:
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.get(reverse("reporting:sales_purchase"))
    assert resp.status_code == 200, resp.content.decode("utf-8")[:1000]
    return resp.content.decode("utf-8")


@pytest.mark.django_db
def test_no_leaked_adr_comment_on_report_page(client, manager_user):
    """Defect B: the ADR 0002 comment added to base.html must never
    render as visible text. Django {# ... #} comments are stripped at
    parse time; if this fails, the comment is reaching the browser."""
    html = _sales_purchase_html(client, manager_user)
    for snippet in LEAKED_SNIPPETS:
        assert snippet not in html


@pytest.mark.django_db
def test_no_leaked_adr_comment_on_audit_page(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.get(reverse("core:audit_list"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    for snippet in LEAKED_SNIPPETS:
        assert snippet not in html


@pytest.mark.django_db
def test_export_link_carries_data_download(client, manager_user):
    """Defect A (server half): the «خروجی اکسل» link is the single
    hook the download mechanism listens for (a[data-download]).
    Without the attribute the click navigates plainly: the file still
    downloads, but no fetch runs and no toast ever fires."""
    html = _sales_purchase_html(client, manager_user)
    m = re.search(r'<a[^>]*>خروجی اکسل</a>', html)
    assert m is not None, "export link not found on the sales-purchase page"
    tag = m.group(0)
    assert "data-download" in tag, f"export link lost data-download: {tag}"
    assert "export=xlsx" in tag, f"export link lost export=xlsx: {tag}"


@pytest.mark.django_db
def test_sales_purchase_page_loads_feedback_script(client, manager_user):
    """Defect A (server half): the page must load hesabb_forms.js —
    without it no click/submit/htmx listener exists at all, while the
    htmx-native indicator/disabled still works, which is exactly the
    observed split (C/D pass, A fails)."""
    html = _sales_purchase_html(client, manager_user)
    assert "hesabb_forms" in html
    assert "htmx-config" in html

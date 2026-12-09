"""Phase 1 — uniform print CSS (gem/print-live-search).

The audit found: the app header (search box + «ثبت سند جدید») prints on
paper because the compiled stylesheet only hides aside/nav/.print:hidden,
and reports have no A4 print layout at all.

The fix is a dedicated print stylesheet (static/css/print.css) instead of
editing the compiled Tailwind output: static/css/app.css is a protected,
compiled file and CI does not rebuild it. print.css is linked in base.html
(after app.css) and in the two standalone print pages.
"""

from __future__ import annotations

import pytest
from django.contrib.staticfiles import finders
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env
from tests.test_ui1_ci_fixes import _login

PRINT_CSS = "static/css/print.css"


def _read_print_css() -> str:
    path = finders.find("css/print.css")
    assert path is not None, "print.css is not served by staticfiles"
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_print_css_has_a4_page_rule():
    css = _read_print_css()
    assert "@page" in css
    assert "size: A4" in css
    assert "margin: 12mm" in css


def test_print_css_hides_chrome_and_repeats_table_headers():
    css = _read_print_css()
    assert "#hesabb-toast-root" in css
    assert ".hesabb-skip" in css
    # Long tables must repeat their header on every printed page.
    assert "table-header-group" in css
    # Rows must not split across pages.
    assert "break-inside: avoid" in css
    # Wide tables live in overflow-x-auto boxes on screen; in print the
    # scroll container would clip them.
    assert "overflow: visible" in css
    # Print-only content (the uniform report header) is hidden on screen.
    assert ".print-only" in css


@pytest.mark.django_db
def test_base_pages_link_print_css_and_hide_headers(client, manager_user):
    """Q1: both base.html headers (mobile + desktop) carry print:hidden,
    and every page loads print.css after app.css."""
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode("utf-8")
    # ManifestStaticFilesStorage hashes the name (print.<hash>.css).
    assert "css/print." in html
    assert html.index("css/app.") < html.index("css/print.")
    # Mobile header (base.html) and dashboard's own mobile header.
    assert html.count("print:hidden") >= 2
    # The desktop header carries print:hidden too.
    assert 'print:hidden' in html


@pytest.mark.django_db
def test_standalone_print_pages_link_print_css(client, manager_user):
    """The two standalone A4 pages load the shared print stylesheet."""
    from apps.commerce.models import Invoice

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.post(
        reverse("commerce:invoice_create"),
        {
            "invoice_type": "sales",
            "sale_mode": "cash",
            "financial_account_id": str(cash.id),
            "effective_date_jalali": "1405/09/12",
            "party_id": str(customer.id),
            "line_item": [str(service.id)],
            "line_expense_account": [""],
            "line_qty": ["1"],
            "line_price": ["۵۰٬۰۰۰"],
            "line_discount": [""],
            "line_description": [""],
            "action": "post",
        },
    )
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    inv = Invoice.objects.get(business=biz)
    html = client.get(reverse("commerce:invoice_print", args=[inv.id])).content.decode("utf-8")
    assert "css/print." in html
    assert "data-hesabb-print" in html


@pytest.mark.django_db
def test_report_pages_carry_print_only_business_header(client, manager_user):
    """Q3: reports print a uniform header with the business name."""
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("reporting:sales_purchase")).content.decode("utf-8")
    assert "print-only print-header" in html
    assert biz.name in html

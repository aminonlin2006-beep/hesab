"""Phase 3 — full print coverage (gem/print-live-search).

Every accounting page gets a print button (shared include
components/print_button.html -> data-hesabb-print, strict CSP: no inline
handlers). Pages with a search box get it inside list_filters.html; the
accounts list (no search box) gets the include directly. The dashboard
print button lives in core/dashboard.html, so reporting/dashboard and
reporting/hub inherit it.
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import (
    _adj_post,
    _cash_env,
    _count_env,
    _count_post,
    _invoice_env,
    _journal_post,
    _opening_post,
    _post_cash,
    _return_env,
    _return_post,
)
from tests.test_print_views import _posted_cash_sale
from tests.test_ui1_ci_fixes import _login

PRINT = "data-hesabb-print"

PAGE_URLS = [
    ("core:dashboard", ()),
    ("core:audit_list", ()),
    ("reporting:contra_balances", ()),
    ("reporting:imports", ()),
    ("reporting:history_import", ()),
    ("reporting:portable_export", ()),
    ("ledger:coa_list", ()),
    ("ledger:fiscal_years", ()),
    ("treasury:petty_cash", ()),
    ("treasury:cash_count_list", ()),
    ("treasury:opening_balance", ()),
    ("treasury:party_adjustment_list", ()),
    ("treasury:account_list", ()),
    ("inventory:stock_count_list", ()),
    ("inventory:transfer_list", ()),
    ("inventory:warehouse_list", ()),
    ("commerce:invoice_list", ()),
    ("commerce:party_list", ()),
    ("inventory:item_list", ()),
    ("treasury:cheque_list", ()),
    ("treasury:tx_list", ()),
    ("ledger:entry_list", ()),
]


@pytest.mark.django_db
@pytest.mark.parametrize("name,args", PAGE_URLS)
def test_print_button_on_pages(client, manager_user, name, args):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    resp = client.get(reverse(name, args=args))
    assert resp.status_code == 200, (name, resp.status_code)
    assert PRINT in resp.content.decode("utf-8"), name


@pytest.mark.django_db
def test_print_button_on_fiscal_year_close(client, manager_user):
    from apps.ledger.models import FiscalYear

    biz, _customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    fy = FiscalYear.objects.get(business=biz)
    html = client.get(reverse("reporting:fiscal_year_close", args=[fy.id])).content.decode("utf-8")
    assert PRINT in html


@pytest.mark.django_db
def test_reporting_dashboard_and_hub_redirect_to_dashboard(client, manager_user):
    # Both are redirects to core:dashboard (no own template); the dashboard
    # itself carries the print button, so printing from there covers them.
    _invoice_env(manager_user)
    client.force_login(manager_user)
    for name in ("reporting:dashboard", "reporting:hub"):
        resp = client.get(reverse(name))
        assert resp.status_code == 302, name
        assert resp.url.startswith(reverse("core:dashboard")), name
    html = client.get(reverse("core:dashboard")).content.decode("utf-8")
    assert PRINT in html


@pytest.mark.django_db
def test_print_button_on_review_pages(client, manager_user):
    env = _cash_env(manager_user)
    biz, customer, service, cash, _bank = env
    _login(client, manager_user, biz)

    # tx review
    html = _post_cash(client, customer, service, mode="cash", account=cash, action="review").content.decode()
    assert "بازبینی" in html and PRINT in html

    # manual-journal review
    html = _journal_post(client, ["۱۰۰٬۰۰۰", ""], ["", "۱۰۰٬۰۰۰"], "review").content.decode()
    assert "بازبینی سند دستی" in html and PRINT in html

    # opening-balance review
    html = _opening_post(client, customer, cash, "review").content.decode()
    assert "بازبینی اطلاعات اول دوره" in html and PRINT in html

    # multi-pay review (needs a posted invoice to pay)
    from tests.test_batch5b import _sale

    # Review 1 (Major 2): fixed dates inside fiscal year 1405
    # (1405/01/01–1405/12/29) — the test must not depend on the system
    # clock, or it breaks when the date leaves 1405.
    inv = _sale(biz, customer, service, manager_user, "1405/09/12", 5_000_000)
    from apps.commerce.previews import amount_input_text

    unit = biz.display_currency
    data = {
        "invoice_id": str(inv.id), "direction": "in", "party_id": str(customer.id),
        "effective_date_jalali": "1405/09/12", "idempotency_key": "mp-print-1", "description": "",
        "row_method": ["cash"], "row_fa": [str(cash.id)],
        "row_amount": [amount_input_text(2_000_000, unit)],
        "row_serial": [""], "row_sayad": [""], "row_bank": [""],
        "row_due": [""],
    }
    html = client.post(reverse("treasury:multi_pay"), {**data, "action": "review"}).content.decode()
    assert "بازبینی" in html and PRINT in html

    # cheque review
    chq_data = {"kind": "received", "party_id": str(customer.id), "amount": "۱۰۰٬۰۰۰", "serial": "۵۵۵",
                "due_date_jalali": "1405/09/13", "effective_date_jalali": "1405/09/12",
                "bank_name": "ملت", "idempotency_key": "chq-print-1"}
    html = client.post(reverse("treasury:cheque_create"), {**chq_data, "action": "review"}).content.decode()
    assert "بازبینی" in html and PRINT in html

    # party-adjustment review (same business: the multi-pay step above
    # already posted a sale for this customer, so the adjustment has a
    # balance to decrease; a second _adj_env would re-create fiscal
    # year 1405 on the same business and raise the overlap error)
    from apps.ledger.models import Account

    contra = Account.objects.filter(
        business=biz, code__startswith="61", is_postable=True, is_active=True
    ).order_by("code").first()
    html = _adj_post(client, customer, contra, "review").content.decode()
    assert "بازبینی اصلاح حساب" in html and PRINT in html


@pytest.mark.django_db
def test_print_button_on_count_review(client, manager_user):
    _biz, items = _count_env(manager_user)
    client.force_login(manager_user)
    html = _count_post(client, items, ["۸", "", ""], ["", "", ""], "review").content.decode()
    assert "بازبینی انبارگردانی" in html and PRINT in html


@pytest.mark.django_db
def test_print_button_on_return_form_and_review(client, manager_user):
    _biz, purch, _item = _return_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_return", args=[purch.id])).content.decode()
    assert "برگشت از خرید" in html and PRINT in html
    html = _return_post(client, purch, "۴", "review").content.decode()
    assert "بازبینی برگشت از خرید" in html and PRINT in html

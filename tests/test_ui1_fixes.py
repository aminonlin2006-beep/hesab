"""Tests for Task ui1 UI fixes (pagination, report dates, 404/500, export, and smaller fixes)."""

from __future__ import annotations

import datetime

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env


def _login(client, user, biz):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()


def _post_service_invoice(biz, party, service_item, user, day_str: str, price_rial: int = 100_000):
    from apps.commerce.models import Invoice
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian

    return post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian(day_str),
        party=party,
        lines=[InvoiceLineInput(item=service_item, qty_milli=1_000, unit_price_rial=price_rial)],
        actor=user,
    )


@pytest.mark.django_db
def test_party_statement_excel_export_returns_xlsx(client, manager_user):
    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    _post_service_invoice(biz, customer, service, manager_user, "1405/02/10", 250_000)
    _login(client, manager_user, biz)

    url = reverse("reporting:parties") + f"?section=statement&party_id={customer.id}&export=xlsx"
    resp = client.get(url)
    assert resp.status_code == 200
    assert (
        resp["Content-Type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert ".xlsx" in resp["Content-Disposition"]
    assert resp.content[:2] == b"PK"


@pytest.mark.django_db
def test_invoice_list_pagination_and_filter_preservation(client, manager_user):
    from apps.commerce.services import create_party

    biz, _customer, service, _cash, _bank = _cash_env(manager_user)
    special_party = create_party(
        business=biz, name="مشتری صفحه‌بندی ویژه", is_customer=True, actor=manager_user
    )
    for _ in range(55):
        _post_service_invoice(biz, special_party, service, manager_user, "1405/02/15", 10_000)

    _login(client, manager_user, biz)
    base_url = reverse("commerce:invoice_list")

    # Page 1: 50 rows and «از ۵۵»
    resp1 = client.get(base_url)
    assert resp1.status_code == 200
    assert len(resp1.context["records"]) == 50
    html1 = resp1.content.decode("utf-8")
    assert "از ۵۵" in html1
    assert "نمایش ۱ تا ۵۰ از ۵۵" in html1

    # Page 2: remaining 5 rows
    resp2 = client.get(base_url + "?page=2")
    assert resp2.status_code == 200
    assert len(resp2.context["records"]) == 5

    # Filter (?q=...) preserved in next-page link
    resp_q = client.get(base_url, {"q": "ویژه"})
    assert resp_q.status_code == 200
    assert len(resp_q.context["records"]) == 50
    html_q = resp_q.content.decode("utf-8")
    assert "page=2" in html_q
    assert "q=" in html_q


@pytest.mark.django_db
def test_items_list_sorts_numeric_codes_naturally(client, manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    for code in ("102", "2", "13"):
        create_item(
            business=biz,
            item_type=Item.TYPE_GOODS,
            code=code,
            name=f"کالا {code}",
            actor=manager_user,
        )

    _login(client, manager_user, biz)
    # The list default sort is now name (alphabetical); the natural
    # code order lives behind the explicit "code" sort option.
    resp = client.get(reverse("inventory:item_list"), {"sort": "code"})
    assert resp.status_code == 200
    codes = [it.code for it in resp.context["items"] if it.code in {"2", "13", "102"}]
    assert codes == ["2", "13", "102"]


@pytest.mark.django_db
def test_report_date_filter_placeholders_and_no_gregorian_year(client, manager_user):
    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    _post_service_invoice(biz, customer, service, manager_user, "1405/02/10", 120_000)
    _login(client, manager_user, biz)

    resp = client.get(
        reverse("reporting:parties") + f"?section=statement&party_id={customer.id}&date_from=1405/01/01"
    )
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "خالی = از ابتدای سال" in html
    assert "خالی = تا امروز" in html
    assert "بازهٔ گزارش:" in html
    assert "نمایش همهٔ ستون‌ها" in html

    # No Gregorian year (e.g. 2026 / current year) in generated_at header
    current_greg_year = str(datetime.date.today().year)
    assert f"تهیه‌شده در {current_greg_year}" not in html
    assert "2026/" not in html

    # As-of note on balances/aging section
    resp_aging = client.get(reverse("reporting:parties") + "?section=aging")
    assert resp_aging.status_code == 200
    assert "مانده‌ها و سن بدهی تا تاریخ" in resp_aging.content.decode("utf-8")


@pytest.mark.django_db
def test_persian_404_and_self_contained_500(client, manager_user, settings):
    settings.DEBUG = False
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    resp = client.get("/this-page-definitely-does-not-exist-ui1/")
    assert resp.status_code == 404
    html = resp.content.decode("utf-8")
    assert "صفحهٔ مورد نظر پیدا نشد" in html
    assert "بازگشت به پیشخوان" in html

    # 500.html must render with zero context (no request, no user)
    html_500 = render_to_string("500.html", {})
    assert "خطایی در سامانه رخ داد" in html_500
    assert 'href="/"' in html_500


@pytest.mark.django_db
def test_smaller_ui1_fixes(client, manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    inv = _post_service_invoice(biz, customer, service, manager_user, "1405/02/10", 150_000)
    goods = create_item(
        business=biz, item_type=Item.TYPE_GOODS, code="77", name="پیچ و مهره", actor=manager_user
    )

    _login(client, manager_user, biz)

    # Pre-invoices chip on invoices list
    inv_resp = client.get(reverse("commerce:invoice_list"))
    inv_html = inv_resp.content.decode("utf-8")
    assert "پیش‌فاکتورها" in inv_html
    assert "status=draft" in inv_html
    assert "viewport-fit=cover" in inv_html
    assert "پرش به محتوا" in inv_html
    assert 'id="main"' in inv_html

    # Empty status column hidden on active parties list (all badges None)
    parties_resp = client.get(reverse("commerce:party_list"))
    parties_html = parties_resp.content.decode("utf-8")
    assert '<th class="p-2.5 font-medium">وضعیت</th>' not in parties_html

    # Kardex & cash/bank turnover desktop titles
    kardex_html = client.get(reverse("inventory:item_kardex", args=[goods.id])).content.decode("utf-8")
    assert f"کاردکس {goods.name}" in kardex_html
    turnover_html = client.get(reverse("treasury:account_turnover", args=[cash.id])).content.decode("utf-8")
    assert f"گردش {cash.name}" in turnover_html

    # Journal entry back link points to its source invoice
    je_html = client.get(reverse("ledger:entry_detail", args=[inv.journal_entry_id])).content.decode("utf-8")
    assert reverse("commerce:invoice_detail", args=[inv.id]) in je_html


@pytest.mark.django_db
def test_pagination_shows_count_on_single_page(client, manager_user):
    """Single-page lists still show «نمایش ۱ تا N از N», without page links."""
    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    _post_service_invoice(biz, customer, service, manager_user, "1405/02/10", 100_000)
    _login(client, manager_user, biz)

    html = client.get(reverse("commerce:invoice_list")).content.decode("utf-8")
    assert "نمایش ۱ تا ۱ از ۱" in html
    assert "page=2" not in html

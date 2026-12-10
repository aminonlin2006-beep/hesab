"""UI redesign phase 3 — structure (audit §1 + §3 remainders, §5.3 step 3).

Non-protected items only: «+ جدید» buttons on the three lists (locked in
— they already existed since the initial commit, the audit's §3 claim
was stale), pagination of the long reports (inventory stock + profit &
loss gross-profit table) with «صفحهٔ X از N», Excel export on the
balance sheet / income statement / bestsellers & slow items / year
comparison (invoice-profit export already existed — locked in), and a
visible date-range filter + Excel export on the account turnover page.

The menu rearrangement itself (navigation.py — protected) lives in the
phase-3 menu bundle (~/workspace/hesab-ui-redesign-work/) with its own
test file; it is NOT covered here. PostgreSQL only; no existing test
is touched.
"""

from __future__ import annotations

from io import BytesIO

import pytest
from django.urls import reverse
from openpyxl import load_workbook

from tests.test_phase5b_forms import _cash_env, _invoice_env, _post_cash, _post_invoice
from tests.test_ui1_ci_fixes import _login


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    """Pages render {% static %}; the clone has no collected manifest."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def _get(client, name, *args, **kwargs):
    query = kwargs.pop("query", "")
    resp = client.get(reverse(name, args=args) + query)
    assert resp.status_code == 200, resp.content.decode()[:600]
    return resp


def _xlsx_rows(resp):
    assert resp.status_code == 200, resp.content.decode()[:600]
    assert "spreadsheetml.sheet" in resp["Content-Type"], resp["Content-Type"]
    assert resp["Content-Disposition"].endswith('.xlsx"'), resp["Content-Disposition"]
    wb = load_workbook(BytesIO(resp.content))
    return [[c.value for c in row] for row in wb.active.iter_rows()]


def _env(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    return biz, customer, service, cash, bank


def _many_goods(biz, manager_user, count, prefix="PG"):
    """Goods items; create_item auto-creates a zero StockBalance each."""
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    return [
        create_item(
            business=biz, item_type=Item.TYPE_GOODS, code=f"{prefix}-{i}",
            name=f"کالای صفحه‌بندی {i}", actor=manager_user,
        )
        for i in range(1, count + 1)
    ]


# --- «+ جدید» buttons on the lists (audit §3 — already present, locked in) ---

@pytest.mark.django_db
def test_new_buttons_present_on_all_three_lists(client, manager_user):
    _env(client, manager_user)
    sales = _get(client, "commerce:invoice_list", query="?type=sales").content.decode()
    assert "+ فاکتور فروش" in sales and "+ فاکتور خرید" not in sales
    purchase = _get(client, "commerce:invoice_list", query="?type=purchase").content.decode()
    assert "+ فاکتور خرید" in purchase and "+ فاکتور فروش" not in purchase
    txs = _get(client, "treasury:tx_list").content.decode()
    assert "+ دریافت" in txs and "+ پرداخت" in txs
    cheques = _get(client, "treasury:cheque_list").content.decode()
    assert "+ دریافت چک" in cheques and "+ صدور چک" in cheques


# --- Mobile bottom nav: «دریافت» replaces «گزارش‌ها» (audit §1.3) -----------

@pytest.mark.django_db
def test_bottom_nav_has_receipt_not_reports_sheet(client, manager_user):
    _env(client, manager_user)
    html = _get(client, "core:dashboard").content.decode()
    start = html.index('<nav aria-label="منوی اصلی"')
    bottom_nav = html[start:html.index("</nav>", start)]
    assert "openSheet('reports')" not in bottom_nav
    assert "tx_type=receipt" in bottom_nav and ">دریافت<" in bottom_nav
    # The reports tile on the dashboard still opens the reports sheet.
    assert "openSheet('reports')" in html


# --- Pagination: inventory stock report (§5.2) -------------------------------

@pytest.mark.django_db
def test_inventory_stock_report_is_paginated(client, manager_user):
    biz, _customer, _service, _cash, _bank = _env(client, manager_user)
    _many_goods(biz, manager_user, 52)  # 3 from _invoice_env + 52 = 55 rows
    page1 = _get(client, "reporting:inventory").content.decode()
    assert "صفحهٔ ۱ از ۲" in page1
    assert "نمایش ۱ تا ۵۰ از ۵۵" in page1
    assert page1.count("<tr data-href") == 50
    page2 = _get(client, "reporting:inventory", query="?page=2").content.decode()
    assert "صفحهٔ ۲ از ۲" in page2
    assert page2.count("<tr data-href") == 5


@pytest.mark.django_db
def test_inventory_export_still_covers_all_rows(client, manager_user):
    biz, _customer, _service, _cash, _bank = _env(client, manager_user)
    _many_goods(biz, manager_user, 52)
    resp = client.get(reverse("reporting:inventory") + "?export=xlsx")
    rows = _xlsx_rows(resp)
    assert rows[0][0] == "کد کالا"
    assert len(rows) == 1 + 55


# --- Pagination: profit & loss gross-profit table (§5.2) ----------------------

@pytest.mark.django_db
def test_management_profit_table_is_paginated(client, manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    services = [
        create_item(
            business=biz, item_type=Item.TYPE_SERVICE, code=f"PS-{i}",
            name=f"خدمت سود {i}", actor=manager_user,
        )
        for i in range(1, 56)
    ]
    resp = _post_invoice(
        client, customer, services, date="1405/09/12",
        prices=["۱۰۰۰"] * 55, qtys=["1"] * 55, action="post", invoice_type="sales",
    )
    assert resp.status_code == 302, resp.content.decode()[:800]
    page1 = _get(client, "reporting:management", query="?section=income").content.decode()
    assert "صفحهٔ ۱ از ۲" in page1
    page2 = _get(client, "reporting:management", query="?section=income&page=2").content.decode()
    assert "صفحهٔ ۲ از ۲" in page2


# --- Excel export: balance sheet / income / gross profit (§3) ----------------

@pytest.mark.django_db
def test_balance_sheet_excel_export(client, manager_user):
    biz, customer, service, cash, _bank = _env(client, manager_user)
    _post_cash(client, customer, service, mode="cash", account=cash, action="review")
    resp = _post_cash(client, customer, service, mode="cash", account=cash, action="post")
    assert resp.status_code == 302, resp.content.decode()[:800]
    html = _get(client, "reporting:management", query="?section=balance").content.decode()
    assert "export=xlsx" in html
    resp = client.get(reverse("reporting:management") + "?section=balance&export=xlsx")
    rows = _xlsx_rows(resp)
    assert rows[0] == ["بخش", "کد حساب", "نام حساب", "مبلغ (ریال)"]
    labels = [r[0] for r in rows[1:]]
    assert "جمع دارایی‌ها" in labels
    assert "جمع بدهی‌ها و حقوق مالکانه" in labels


@pytest.mark.django_db
def test_income_statement_excel_export(client, manager_user):
    biz, customer, service, cash, _bank = _env(client, manager_user)
    _post_cash(client, customer, service, mode="cash", account=cash, action="review")
    resp = _post_cash(client, customer, service, mode="cash", account=cash, action="post")
    assert resp.status_code == 302, resp.content.decode()[:800]
    resp = client.get(reverse("reporting:management") + "?section=income&export=xlsx")
    rows = _xlsx_rows(resp)
    assert rows[0] == ["شرح", "مبلغ (ریال)"]
    labels = [r[0] for r in rows[1:]]
    assert "سود (زیان) خالص دوره" in labels


@pytest.mark.django_db
def test_gross_profit_excel_export_unchanged(client, manager_user):
    _env(client, manager_user)
    resp = client.get(reverse("reporting:management") + "?export=xlsx")
    rows = _xlsx_rows(resp)
    assert rows[0][0] == "کد کالا/خدمت"


@pytest.mark.django_db
def test_invoice_profit_excel_export_already_worked(client, manager_user):
    biz, customer, service, cash, _bank = _env(client, manager_user)
    _post_cash(client, customer, service, mode="cash", account=cash, action="review")
    resp = _post_cash(client, customer, service, mode="cash", account=cash, action="post")
    assert resp.status_code == 302, resp.content.decode()[:800]
    html = _get(client, "reporting:invoice_profit").content.decode()
    assert "export=xlsx" in html
    rows = _xlsx_rows(client.get(reverse("reporting:invoice_profit") + "?export=xlsx"))
    assert rows[0][0] == "تاریخ"
    assert len(rows) == 2  # header + the one posted sale


# --- Excel export: bestsellers / slow items + year comparison (§3) -----------

@pytest.mark.django_db
def test_item_performance_excel_export(client, manager_user):
    biz, customer, service, cash, _bank = _env(client, manager_user)
    _post_cash(client, customer, service, mode="cash", account=cash, action="review")
    resp = _post_cash(client, customer, service, mode="cash", account=cash, action="post")
    assert resp.status_code == 302, resp.content.decode()[:800]
    html = _get(client, "reporting:item_performance").content.decode()
    assert "export=xlsx" in html
    rows = _xlsx_rows(client.get(reverse("reporting:item_performance") + "?export=xlsx"))
    assert rows[0][0] == "کد کالا"
    assert any(r and r[0] == "کالاهای راکد" for r in rows)


@pytest.mark.django_db
def test_yoy_excel_export_with_previous_year(client, manager_user):
    from apps.core.types import jalali_to_gregorian
    from apps.ledger.services import create_fiscal_year

    biz, _customer, _service, _cash, _bank = _env(client, manager_user)
    create_fiscal_year(
        business=biz, name="۱۴۰۴",
        start_date=jalali_to_gregorian("1404/01/01"),
        end_date=jalali_to_gregorian("1404/12/29"), actor=manager_user,
    )
    html = _get(client, "reporting:yoy_comparison").content.decode()
    assert "export=xlsx" in html
    rows = _xlsx_rows(client.get(reverse("reporting:yoy_comparison") + "?export=xlsx"))
    assert rows[0][0] == "ماه"
    assert rows[1][0] == "فروردین"
    assert rows[-1][0] == "جمع سال"
    assert len(rows) == 1 + 12 + 1


@pytest.mark.django_db
def test_yoy_export_without_previous_year_falls_back_to_page(client, manager_user):
    _env(client, manager_user)
    resp = client.get(reverse("reporting:yoy_comparison") + "?export=xlsx")
    assert resp.status_code == 200
    assert "spreadsheetml" not in resp["Content-Type"]
    assert "سال مالی قبلی برای مقایسه ثبت نشده است." in resp.content.decode()


# --- Account turnover: date filter + Excel export (§3) ------------------------

def _post_two_cash_sales(client, customer, service, cash):
    for _ in range(2):
        _post_cash(client, customer, service, mode="cash", account=cash, action="review")
        resp = _post_cash(client, customer, service, mode="cash", account=cash, action="post")
        assert resp.status_code == 302, resp.content.decode()[:800]


@pytest.mark.django_db
def test_turnover_date_filter_and_opening_balance(client, manager_user):
    biz, customer, service, cash, _bank = _env(client, manager_user)
    _post_two_cash_sales(client, customer, service, cash)
    html = _get(client, "treasury:account_turnover", cash.id).content.decode()
    assert 'name="date_from"' in html and 'name="date_to"' in html
    assert "خروجی اکسل" in html
    assert "گردشی ثبت نشده است." not in html
    # Range after both movements: no rows, opening balance is the full ۲۰۰٬۰۰۰ تومان.
    after = _get(
        client, "treasury:account_turnover", cash.id,
        query="?date_from=1405/09/13",
    ).content.decode()
    assert "گردشی ثبت نشده است." in after
    assert "ماندهٔ ابتدای بازه" in after
    assert "۲۰۰٬۰۰۰ تومان" in after
    # In-range: the two movements are shown, opening balance is zero.
    in_range = _get(
        client, "treasury:account_turnover", cash.id,
        query="?date_from=1405/09/12&date_to=1405/09/12",
    ).content.decode()
    assert "گردشی ثبت نشده است." not in in_range
    # Invalid date: error shown, full list restored.
    bad = _get(
        client, "treasury:account_turnover", cash.id, query="?date_from=1405/13/40",
    ).content.decode()
    assert "فرمت تاریخ شمسی نامعتبر است" in bad
    assert "گردشی ثبت نشده است." not in bad


@pytest.mark.django_db
def test_turnover_excel_export_respects_date_filter(client, manager_user):
    biz, customer, service, cash, _bank = _env(client, manager_user)
    _post_two_cash_sales(client, customer, service, cash)
    rows = _xlsx_rows(client.get(reverse("treasury:account_turnover", args=[cash.id]) + "?export=xlsx"))
    assert rows[0][0] == "تاریخ"
    assert len(rows) == 1 + 2
    assert rows[1][4] == 1_000_000  # مبلغ (ریال) of one cash sale
    empty = _xlsx_rows(
        client.get(reverse("treasury:account_turnover", args=[cash.id]) + "?date_from=1405/09/13&export=xlsx")
    )
    assert len(empty) == 1  # header only


@pytest.mark.django_db
def test_turnover_print_view_still_shows_full_list(client, manager_user):
    biz, customer, service, cash, _bank = _env(client, manager_user)
    _post_two_cash_sales(client, customer, service, cash)
    html = _get(client, "treasury:account_turnover_print", cash.id).content.decode()
    assert "گردشی ثبت نشده است." not in html


@pytest.mark.django_db
def test_turnover_print_keeps_selected_date_range(client, manager_user):
    """CodeRabbit review 2 on PR #5, Major: the print used to drop the
    selected range and show every movement. The print now renders the
    same filtered rows and opening balance as the display page."""
    biz, customer, service, cash, _bank = _env(client, manager_user)
    _post_two_cash_sales(client, customer, service, cash)
    # Range after both movements: no rows, opening balance is the full ۲۰۰٬۰۰۰ تومان.
    after = _get(
        client, "treasury:account_turnover_print", cash.id,
        query="?date_from=1405/09/13",
    ).content.decode()
    assert "گردشی ثبت نشده است." in after
    assert "ماندهٔ ابتدای بازه" in after
    assert "۲۰۰٬۰۰۰ تومان" in after
    assert "بازهٔ گردش: از 1405/09/13 تا امروز" in after
    # In-range: both movements, opening balance zero.
    in_range = _get(
        client, "treasury:account_turnover_print", cash.id,
        query="?date_from=1405/09/12&date_to=1405/09/12",
    ).content.decode()
    assert "گردشی ثبت نشده است." not in in_range
    assert "ماندهٔ ابتدای بازه" in in_range
    # Invalid date: error shown, full list restored.
    bad = _get(
        client, "treasury:account_turnover_print", cash.id,
        query="?date_from=1405/13/40",
    ).content.decode()
    assert "فرمت تاریخ شمسی نامعتبر است" in bad
    assert "گردشی ثبت نشده است." not in bad
    # The print link on the filtered display page carries the dates.
    page = _get(
        client, "treasury:account_turnover", cash.id,
        query="?date_from=1405/09/12&date_to=1405/09/12",
    ).content.decode()
    assert f"/treasury/accounts/{cash.id}/turnover/print/?date_from=1405%2F09%2F12" in page

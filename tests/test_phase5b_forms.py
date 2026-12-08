"""Phase 5b (forms) – Fix-22 / Fix-24 input handling and number-to-words."""

from __future__ import annotations

import json
import re

import pytest
from django.urls import reverse

from apps.core.form_inputs import FormInputError, parse_form_amount, parse_form_qty
from apps.core.types import amount_in_words, number_to_persian_words


# --------------------------------------------------------------------------- pure helpers
@pytest.mark.parametrize(
    "value, words",
    [
        (0, "صفر"),
        (100, "صد"),
        (1001, "یک هزار و یک"),
        (1_000_000_000, "یک میلیارد"),
        (6_710_000, "شش میلیون و هفتصد و ده هزار"),
        (215, "دویست و پانزده"),
        (19, "نوزده"),
    ],
)
def test_number_to_persian_words(value, words):
    assert number_to_persian_words(value) == words


def test_amount_in_words_uses_display_unit():
    assert amount_in_words(67_100_000, "toman") == "شش میلیون و هفتصد و ده هزار تومان"
    assert amount_in_words(15, "toman") == "پانزده ریال"
    assert amount_in_words(1_500, "rial") == "یک هزار و پانصد ریال"


@pytest.mark.parametrize(
    "raw, unit, rial",
    [
        ("۱۵۰٬۰۰۰", "toman", 1_500_000),
        ("150,000", "toman", 1_500_000),
        ("۱۲۳٫۵", "toman", 1_235),
        ("", "toman", 0),
        ("150000", "rial", 150_000),
    ],
)
def test_parse_form_amount(raw, unit, rial):
    assert parse_form_amount(raw, unit) == rial


@pytest.mark.parametrize("raw, unit", [("123.55", "toman"), ("1,5", "toman"), ("12.5", "rial"), ("abc", "toman")])
def test_parse_form_amount_rejects_in_persian(raw, unit):
    with pytest.raises(FormInputError) as info:
        parse_form_amount(raw, unit, row=2)
    assert info.value.message.startswith("ردیف ۲:")
    assert not re.search(r"[A-Za-z]{3,}", info.value.message.replace(raw, ""))


def test_parse_form_qty():
    assert parse_form_qty("۱٫۵") == 1_500
    assert parse_form_qty("2") == 2_000
    assert parse_form_qty("۱٬۵۰۰") == 1_500_000
    for raw in ("1,5", "۱،۵"):
        with pytest.raises(FormInputError, match="برای اعشار از ممیز «٫» یا نقطه استفاده کنید"):
            parse_form_qty(raw, row=1)


# --------------------------------------------------------------------------- invoice form
def _invoice_env(manager_user):
    from apps.commerce.services import create_party
    from apps.core.models import BusinessMembership
    from apps.inventory.models import Item
    from apps.inventory.services import create_item, ensure_default_warehouse
    from apps.ledger.services import create_fiscal_year, seed_default_coa
    from apps.core.types import jalali_to_gregorian

    biz = BusinessMembership.objects.get(user=manager_user).business
    seed_default_coa(biz, manager_user)
    create_fiscal_year(
        business=biz,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    ensure_default_warehouse(biz)
    customer = create_party(business=biz, name="مشتری فرم", is_customer=True, actor=manager_user)
    items = [
        create_item(business=biz, item_type=Item.TYPE_GOODS, code=f"F-{i}", name=f"کالای فرم {i}", actor=manager_user)
        for i in range(1, 4)
    ]
    return biz, customer, items


def _post_invoice(client, customer, items, *, date, prices, qtys=None, action="draft", invoice_type="sales"):
    qtys = qtys or ["1"] * len(items)
    return client.post(
        reverse("commerce:invoice_create"),
        {
            "invoice_type": invoice_type,
            "effective_date_jalali": date,
            "party_id": str(customer.id),
            "invoice_discount": "",
            "direct_cost": "",
            "description": "",
            "line_item": [str(it.id) for it in items],
            "line_expense_account": [""] * len(items),
            "line_qty": qtys,
            "line_price": prices,
            "line_discount": [""] * len(items),
            "line_description": [f"شرح-{i}" for i in range(1, len(items) + 1)],
            "action": action,
        },
    )


def _rows_in(resp):
    html = resp.content.decode()
    match = re.search(r'<script id="invoice-rows" type="application/json">(.*?)</script>', html, re.S)
    assert match, "rows JSON missing"
    return json.loads(match.group(1)), html


@pytest.mark.django_db
def test_invoice_form_keeps_all_rows_on_invalid_date(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    resp = _post_invoice(client, customer, items, date="1405/13/40", prices=["۱۰۰", "۲۰۰", "۳۰۰"])
    assert resp.status_code == 200
    rows, html = _rows_in(resp)
    assert [r["item"] for r in rows] == [str(it.id) for it in items]
    assert [r["price"] for r in rows] == ["۱۰۰", "۲۰۰", "۳۰۰"]
    assert [r["description"] for r in rows] == ["شرح-1", "شرح-2", "شرح-3"]
    assert "تاریخ نامعتبر است" in html
    assert "Invalid" not in html


@pytest.mark.django_db
def test_invoice_form_amount_in_toman_saved_as_rial(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, items = _invoice_env(manager_user)
    assert biz.display_currency == "toman"
    client.force_login(manager_user)
    resp = _post_invoice(client, customer, items[:1], date="۱۴۰۵/۰۹/۱۲", prices=["۱۵۰٬۰۰۰"])
    assert resp.status_code == 302, resp.content.decode()[:2000]
    inv = Invoice.objects.get(business=biz)
    assert inv.lines.get().unit_price_rial == 1_500_000


@pytest.mark.django_db
def test_invoice_form_rejects_comma_quantity(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    resp = _post_invoice(client, customer, items[:1], date="1405/09/12", prices=["1000"], qtys=["1,5"])
    assert resp.status_code == 200
    rows, html = _rows_in(resp)
    assert rows[0]["qty"] == "1,5"
    assert "برای اعشار از ممیز «٫» یا نقطه استفاده کنید" in html
    assert not Invoice.objects.filter(business=biz).exists()


@pytest.mark.django_db
def test_invoice_form_requires_party(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    resp = client.post(
        reverse("commerce:invoice_create"),
        {"invoice_type": "sales", "effective_date_jalali": "1405/09/12", "party_id": "", "action": "draft"},
    )
    assert resp.status_code == 200
    assert "شخص را انتخاب کنید" in resp.content.decode()


@pytest.mark.django_db
def test_invoice_review_saves_nothing_and_shows_server_totals(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    resp = _post_invoice(
        client, customer, items[:2], date="1405/09/12", prices=["۲۸۵٬۰۰۰", "۱٬۹۸۰٬۰۰۰"], qtys=["10", "2"], action="review"
    )
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "بازبینی فاکتور فروش" in html
    # 10 x 285,000 + 2 x 1,980,000 = 6,810,000 toman
    assert "۶٬۸۱۰٬۰۰۰" in html
    assert "شش میلیون و هشتصد و ده هزار تومان" in html
    assert html.count('name="line_item"') == 2
    assert 'value="review"' not in html
    assert not Invoice.objects.filter(business=biz).exists()


@pytest.mark.django_db
def test_invoice_review_edit_returns_form_with_rows(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    resp = _post_invoice(client, customer, items, date="1405/09/12", prices=["1", "2", "3"], action="edit")
    assert resp.status_code == 200
    rows, html = _rows_in(resp)
    assert [r["price"] for r in rows] == ["1", "2", "3"]
    assert 'value="review"' in html


@pytest.mark.django_db
def test_invoice_post_from_review(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.commerce.services import create_party

    biz, customer, items = _invoice_env(manager_user)
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ فرم", is_customer=False, is_vendor=True, actor=manager_user)
    client.force_login(manager_user)
    resp = _post_invoice(
        client, vendor, items[:1], date="1405/09/12", prices=["۱۰۰٬۰۰۰"], qtys=["5"], action="post", invoice_type="purchase"
    )
    assert resp.status_code == 302
    inv = Invoice.objects.get(business=biz)
    assert inv.status == Invoice.STATUS_POSTED
    assert inv.net_total_rial == 5_000_000


@pytest.mark.django_db
def test_invoice_form_has_no_direct_post_button(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode()
    assert "ثبت قطعی مستقیم" not in html
    assert 'value="review"' in html and "ادامه و بازبینی" in html
    assert 'value="post"' not in html


def _preview(client, party, items, *, prices, qtys, invoice_type="sales", discount=""):
    return client.post(
        reverse("commerce:invoice_form_preview"),
        {
            "invoice_type": invoice_type,
            "effective_date_jalali": "1405/09/12",
            "party_id": str(party.id) if party else "",
            "invoice_discount": discount,
            "direct_cost": "",
            "line_item": [str(it.id) for it in items],
            "line_expense_account": [""] * len(items),
            "line_qty": qtys,
            "line_price": prices,
            "line_discount": [""] * len(items),
            "line_description": [""] * len(items),
        },
    )


@pytest.mark.django_db
def test_invoice_preview_returns_server_amounts(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    data = _preview(client, customer, items[:2], prices=["۲۸۵٬۰۰۰", "۱٬۹۸۰٬۰۰۰"], qtys=["10", "2"], discount="۱۰۰٬۰۰۰").json()
    assert [line["net"] for line in data["lines"]] == ["۲٬۸۵۰٬۰۰۰ تومان", "۳٬۹۶۰٬۰۰۰ تومان"]
    assert data["totals"]["subtotal"] == "۶٬۸۱۰٬۰۰۰ تومان"
    assert data["totals"]["invoice_discount"] == "۱۰۰٬۰۰۰ تومان"
    assert data["totals"]["net_total"] == "۶٬۷۱۰٬۰۰۰ تومان"
    assert data["totals"]["words"] == "شش میلیون و هفتصد و ده هزار تومان"
    assert data["party_balance"] == "مانده: تسویه"
    assert not Invoice.objects.filter(business=biz).exists()


@pytest.mark.django_db
def test_invoice_preview_row_error_does_not_hide_other_rows(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    data = _preview(client, None, items[:2], prices=["1000", "2000"], qtys=["1,5", "3"]).json()
    assert data["lines"][0]["net"] == ""
    assert "برای اعشار از ممیز «٫» یا نقطه استفاده کنید" in data["lines"][0]["error"]
    assert data["lines"][1]["net"] == "۶٬۰۰۰ تومان"
    assert data["totals"]["net_total"] == ""
    assert "شخص را انتخاب کنید" in data["totals"]["hint"]


@pytest.mark.django_db
def test_invoice_preview_shows_party_balance(client, manager_user):
    from apps.commerce.services import InvoiceLineInput, post_invoice, create_party
    from apps.core.types import jalali_to_gregorian

    biz, customer, items = _invoice_env(manager_user)
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ مانده", is_customer=False, is_vendor=True, actor=manager_user)
    post_invoice(
        business=biz,
        invoice_type="purchase",
        effective_date=jalali_to_gregorian("1405/09/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=items[0], qty_milli=2_000, unit_price_rial=1_200_000)],
        actor=manager_user,
    )
    client.force_login(manager_user)
    data = _preview(client, vendor, items[:1], prices=["1"], qtys=["1"], invoice_type="purchase").json()
    assert data["party_balance"] == "مانده: ۲۴۰٬۰۰۰ تومان بستانکار"


@pytest.mark.django_db
def test_invoice_preview_requires_post_permission(client, viewer_user):
    client.force_login(viewer_user)
    resp = client.post(reverse("commerce:invoice_form_preview"), {"invoice_type": "sales"})
    assert resp.status_code == 403


@pytest.mark.django_db
def test_party_search_filters_by_name_and_phone(client, manager_user):
    from apps.commerce.services import create_party

    biz, customer, items = _invoice_env(manager_user)
    create_party(business=biz, name="رضا تأمین", is_customer=False, is_vendor=True, phone="09121112233", actor=manager_user)
    create_party(business=biz, name="مینا خریدار", is_customer=True, phone="09354445566", actor=manager_user)
    client.force_login(manager_user)
    url = reverse("commerce:party_search")
    names = lambda params: [r["name"] for r in client.get(url, params).json()["results"]]  # noqa: E731
    # Section 12-3: every person in every form; the walk-in customer only on the sales side.
    assert "رضا تأمین" in names({"role": "customer", "q": ""})
    assert names({"role": "vendor", "q": "رضا"}) == ["رضا تأمین"]
    assert names({"role": "vendor", "q": "مینا"}) == ["مینا خریدار"]
    assert names({"role": "customer", "q": "۰۹۳۵۴"}) == ["مینا خریدار"]
    assert "مشتری متفرقه" not in names({"role": "vendor", "q": ""})


@pytest.mark.django_db
def test_item_search_by_code_barcode_name_with_default_price(client, manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, customer, items = _invoice_env(manager_user)
    create_item(
        business=biz, item_type=Item.TYPE_GOODS, code="OIL-15", name="روغن آفتابگردان",
        barcode="6260001112223", default_sale_price=2_850_000, actor=manager_user,
    )
    client.force_login(manager_user)
    url = reverse("commerce:item_search")
    by_barcode = client.get(url, {"q": "۶۲۶۰۰۰۱۱۱۲۲۲۳"}).json()["results"]
    assert [r["name"] for r in by_barcode] == ["روغن آفتابگردان"]
    assert by_barcode[0]["price"] == "۲۸۵٬۰۰۰"
    assert client.get(url, {"q": "OIL-15"}).json()["results"][0]["name"] == "روغن آفتابگردان"
    assert client.get(url, {"q": "آفتاب"}).json()["results"][0]["name"] == "روغن آفتابگردان"
    assert client.get(url, {"q": "OIL-15", "type": "purchase"}).json()["results"][0]["price"] == ""


@pytest.mark.django_db
def test_pickers_need_post_permission(client, viewer_user):
    client.force_login(viewer_user)
    assert client.get(reverse("commerce:party_search")).status_code == 403
    assert client.get(reverse("commerce:item_search")).status_code == 403


@pytest.mark.django_db
def test_invoice_form_uses_pickers_and_keeps_selection_after_error(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode()
    assert '<select name="line_item"' not in html and '<select name="party_id"' not in html
    assert "jdatePicker(" in html and "hesabbInvoiceForm(" in html
    resp = _post_invoice(client, customer, items[:1], date="1405/13/01", prices=["1"])
    html = resp.content.decode()
    assert customer.name in html  # the chosen party is shown again
    rows, _ = _rows_in(resp)
    meta = json.loads(re.search(r'<script id="invoice-item-meta" type="application/json">(.*?)</script>', html, re.S).group(1))
    assert meta[rows[0]["item"]]["name"] == items[0].name


def _cash_env(manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item
    from apps.treasury.models import FinancialAccount
    from apps.treasury.services import create_financial_account

    biz, customer, items = _invoice_env(manager_user)
    service = create_item(business=biz, item_type=Item.TYPE_SERVICE, code="SRV-1", name="خدمت نصب", actor=manager_user)
    cash = create_financial_account(business=biz, account_type=FinancialAccount.TYPE_CASH, name="صندوق فرم", actor=manager_user)
    bank = create_financial_account(business=biz, account_type=FinancialAccount.TYPE_BANK, name="بانک فرم", actor=manager_user)
    return biz, customer, service, cash, bank


def _post_cash(client, customer, service, *, mode, account, action):
    return client.post(
        reverse("commerce:invoice_create"),
        {
            "invoice_type": "sales",
            "sale_mode": mode,
            "financial_account_id": str(account.id) if account else "",
            "effective_date_jalali": "1405/09/12",
            "party_id": str(customer.id),
            "line_item": [str(service.id)],
            "line_expense_account": [""],
            "line_qty": ["2"],
            "line_price": ["۵۰٬۰۰۰"],
            "line_discount": [""],
            "line_description": [""],
            "action": action,
        },
    )


@pytest.mark.django_db
def test_cash_sale_from_invoice_form_posts_invoice_and_receipt(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.treasury.allocations import get_invoice_open_balance
    from apps.treasury.models import CashTransaction

    biz, customer, service, cash, bank = _cash_env(manager_user)
    client.force_login(manager_user)
    review = _post_cash(client, customer, service, mode="cash", account=cash, action="review")
    html = review.content.decode()
    assert "بازبینی فروش نقدی" in html and "موجودی صندوق فرم" in html
    assert not Invoice.objects.filter(business=biz).exists()
    resp = _post_cash(client, customer, service, mode="cash", account=cash, action="post")
    assert resp.status_code == 302, resp.content.decode()[:1500]
    inv = Invoice.objects.get(business=biz)
    assert inv.status == Invoice.STATUS_POSTED and inv.net_total_rial == 1_000_000
    rcpt = CashTransaction.objects.get(business=biz)
    assert rcpt.amount_rial == 1_000_000 and rcpt.financial_account_id == cash.id
    assert get_invoice_open_balance(inv)["open_balance"] == 0


@pytest.mark.django_db
def test_sale_mode_rejects_wrong_account_type_and_draft(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, service, cash, bank = _cash_env(manager_user)
    client.force_login(manager_user)
    html = _post_cash(client, customer, service, mode="pos", account=cash, action="post").content.decode()
    assert "حساب بانکی کارت‌خوان را انتخاب کنید" in html
    html = _post_cash(client, customer, service, mode="cash", account=cash, action="draft").content.decode()
    assert "پیش‌نویس فقط برای فروش نسیه ذخیره می‌شود" in html
    assert not Invoice.objects.filter(business=biz).exists()


@pytest.mark.django_db
def test_cash_mode_menu_item_opens_form_in_cash_mode(client, manager_user):
    from apps.core.navigation import build_navigation_context
    from apps.core.permissions import ALL_PERMISSIONS
    from django.http import QueryDict

    biz, customer, service, cash, bank = _cash_env(manager_user)
    ctx = build_navigation_context(set(ALL_PERMISSIONS), "commerce:invoice_create", QueryDict("type=sales&mode=cash"))
    assert ctx["active_nav_item_label"] == "فروش نقدی"
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_create"), {"type": "sales", "mode": "cash"}).content.decode()
    assert "saleMode: 'cash'" in html and "صندوق فرم" in html


# --------------------------------------------------------------------------- «دریافت و پرداخت» forms
def _tx_post(client, **data):
    payload = {"effective_date_jalali": "1405/09/12", "description": "", **data}
    return client.post(reverse("treasury:tx_create") + f"?tx_type={data.get('tx_type', 'receipt')}", payload)


@pytest.mark.django_db
def test_tx_forms_open_for_every_menu_item(client, manager_user):
    _cash_env(manager_user)
    client.force_login(manager_user)
    for tx_type in ("receipt", "payment", "expense_cash", "transfer", "owner_draw", "customer_refund", "free_cash_entry", "pos_settlement"):
        resp = client.get(reverse("treasury:tx_create"), {"tx_type": tx_type})
        assert resp.status_code == 200, tx_type
        assert "ادامه و بازبینی" in resp.content.decode()


@pytest.mark.django_db
def test_receipt_review_then_post_in_toman(client, manager_user):
    from apps.treasury.models import CashTransaction

    biz, customer, service, cash, bank = _cash_env(manager_user)
    client.force_login(manager_user)
    common = dict(tx_type="receipt", party_id=str(customer.id), financial_account_id=str(cash.id), amount="۲۵۰٬۰۰۰", method="cash")
    html = _tx_post(client, action="review", **common).content.decode()
    assert "بازبینی دریافت از مشتری" in html and "۲۵۰٬۰۰۰ تومان" in html and "دویست و پنجاه هزار تومان" in html
    assert "موجودی صندوق فرم" in html
    assert not CashTransaction.objects.filter(business=biz).exists()
    resp = _tx_post(client, action="post", **common)
    assert resp.status_code == 302
    tx = CashTransaction.objects.get(business=biz)
    assert tx.tx_type == "receipt" and tx.amount_rial == 2_500_000 and tx.party_id == customer.id


@pytest.mark.django_db
def test_unpaid_expense_needs_no_cash_account(client, manager_user):
    from apps.ledger.models import Account
    from apps.treasury.models import CashTransaction

    biz, customer, service, cash, bank = _cash_env(manager_user)
    expense = Account.objects.filter(business=biz, code__startswith="61", is_postable=True, is_active=True).order_by("code").first()
    client.force_login(manager_user)
    resp = _tx_post(client, tx_type="expense_accrued", contra_account_code=expense.code, amount="۱۰۰٬۰۰۰", action="post")
    assert resp.status_code == 302, resp.content.decode()[:1500]
    tx = CashTransaction.objects.get(business=biz)
    assert tx.tx_type == "expense_accrued" and tx.financial_account_id is None and tx.amount_rial == 1_000_000


@pytest.mark.django_db
def test_tx_form_errors_are_persian_and_keep_values(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    client.force_login(manager_user)
    html = _tx_post(client, tx_type="receipt", financial_account_id=str(cash.id), amount="۲۵۰٬۰۰۰", action="review").content.decode()
    assert "شخص را انتخاب کنید" in html and 'value="۲۵۰٬۰۰۰"' in html
    html = _tx_post(client, tx_type="payment", amount="12.55", action="review").content.decode()
    assert "حداکثر یک رقم اعشار" in html


@pytest.mark.django_db
def test_owner_forms_need_owner_permission(client, operator_user):
    client.force_login(operator_user)
    assert client.get(reverse("treasury:tx_create"), {"tx_type": "owner_draw"}).status_code == 403
    assert client.get(reverse("treasury:tx_create"), {"tx_type": "receipt"}).status_code in (200, 302)


# --------------------------------------------------------------------------- «اصلاح حساب اشخاص»
def _adj_env(manager_user):
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian
    from apps.ledger.models import Account

    biz, customer, service, cash, bank = _cash_env(manager_user)
    post_invoice(
        business=biz, invoice_type="sales", effective_date=jalali_to_gregorian("1405/09/01"), party=customer,
        lines=[InvoiceLineInput(item=service, qty_milli=1_000, unit_price_rial=5_000_000)], actor=manager_user,
    )
    contra = Account.objects.filter(business=biz, code__startswith="61", is_postable=True, is_active=True).order_by("code").first()
    return biz, customer, contra


def _adj_post(client, customer, contra, action, amount="۱۰۰٬۰۰۰"):
    return client.post(
        reverse("treasury:party_adjustment_create"),
        {
            "party_id": str(customer.id), "account_code": "1104", "direction": "decrease", "amount": amount,
            "contra_account_code": contra.code, "effective_date_jalali": "1405/09/12", "description": "سوخت مطالبه", "action": action,
        },
    )


@pytest.mark.django_db
def test_party_adjustment_review_post_and_reverse(client, manager_user):
    from apps.commerce.previews import party_ledger_balance
    from apps.treasury.models import PartyAdjustment

    biz, customer, contra = _adj_env(manager_user)
    client.force_login(manager_user)
    html = _adj_post(client, customer, contra, "review").content.decode()
    assert "بستانکار شود" in html and "۵۰۰٬۰۰۰ تومان بدهکار ← ۴۰۰٬۰۰۰ تومان بدهکار" in html
    assert not PartyAdjustment.objects.filter(business=biz).exists()
    resp = _adj_post(client, customer, contra, "post")
    assert resp.status_code == 302
    adj = PartyAdjustment.objects.get(business=biz)
    assert adj.status == PartyAdjustment.STATUS_POSTED and adj.amount_rial == 1_000_000
    assert party_ledger_balance(biz, customer.id) == 4_000_000
    detail = client.get(reverse("treasury:party_adjustment_detail", args=[adj.id])).content.decode()
    assert "حذف این سند" in detail
    resp = client.post(
        reverse("treasury:party_adjustment_reverse", args=[adj.id]),
        {"effective_date_jalali": "1405/09/13", "reason": "اشتباه"},
    )
    assert resp.status_code == 302
    adj.refresh_from_db()
    assert adj.status == PartyAdjustment.STATUS_REVERSED
    assert party_ledger_balance(biz, customer.id) == 5_000_000
    assert "اصلاح حساب جدید" in client.get(reverse("treasury:party_adjustment_list")).content.decode()


@pytest.mark.django_db
def test_party_adjustment_operator_forbidden(client, operator_user):
    client.force_login(operator_user)
    assert client.get(reverse("treasury:party_adjustment_create")).status_code == 403
    assert client.get(reverse("treasury:party_adjustment_list")).status_code == 403


# --------------------------------------------------------------------------- returns
def _return_env(manager_user):
    from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
    from apps.core.types import jalali_to_gregorian

    biz, customer, items = _invoice_env(manager_user)
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ برگشت", is_customer=False, is_vendor=True, actor=manager_user)
    purch = post_invoice(
        business=biz, invoice_type="purchase", effective_date=jalali_to_gregorian("1405/09/01"), party=vendor,
        lines=[InvoiceLineInput(item=items[0], qty_milli=10_000, unit_price_rial=100_000)], actor=manager_user,
    )
    return biz, purch, items[0]


def _return_post(client, purch, qty, action):
    line = purch.lines.get()
    return client.post(
        reverse("commerce:invoice_return", args=[purch.id]),
        {"effective_date_jalali": "1405/09/12", "reference_line_id": [str(line.id)], "return_qty": [qty],
         "refunded_direct_cost": "", "description": "", "action": action},
    )


@pytest.mark.django_db
def test_purchase_return_review_then_post(client, manager_user):
    from apps.commerce.models import Invoice

    biz, purch, item = _return_env(manager_user)
    client.force_login(manager_user)
    html = _return_post(client, purch, "۴", "review").content.decode()
    assert "بازبینی برگشت از خرید" in html and "۴۰٬۰۰۰" in html
    assert "۱۰ ← ۶" in html  # stock 10 -> 6
    assert not Invoice.objects.filter(business=biz, invoice_type="purchase_return").exists()
    resp = _return_post(client, purch, "۴", "post")
    assert resp.status_code == 302
    ret = Invoice.objects.get(business=biz, invoice_type="purchase_return")
    assert ret.status == Invoice.STATUS_POSTED and ret.net_total_rial == 400_000


@pytest.mark.django_db
def test_return_form_rejects_too_many_and_comma(client, manager_user):
    from apps.commerce.models import Invoice

    biz, purch, item = _return_env(manager_user)
    client.force_login(manager_user)
    html = _return_post(client, purch, "11", "review").content.decode()
    assert "از ماندهٔ قابل برگشت" in html and 'x-data="hesabbReturnRow(\'11\'' in html
    html = _return_post(client, purch, "1,5", "review").content.decode()
    assert "برای اعشار از ممیز «٫» یا نقطه استفاده کنید" in html
    html = _return_post(client, purch, "", "review").content.decode()
    assert "دست‌کم برای یک قلم تعداد برگشتی وارد کنید" in html
    assert not Invoice.objects.filter(business=biz, invoice_type="purchase_return").exists()


# --------------------------------------------------------------------------- stock count (5b-9)
def _count_env(manager_user):
    from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
    from apps.core.types import jalali_to_gregorian

    biz, customer, items = _invoice_env(manager_user)
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ انبار", is_customer=False, is_vendor=True, actor=manager_user)
    post_invoice(
        business=biz, invoice_type="purchase", effective_date=jalali_to_gregorian("1405/09/01"), party=vendor,
        lines=[InvoiceLineInput(item=items[0], qty_milli=10_000, unit_price_rial=100_000)], actor=manager_user,
    )
    return biz, items


def _count_post(client, items, counted, valuation, action):
    return client.post(
        reverse("inventory:stock_count_list"),
        {"effective_date_jalali": "1405/09/12", "description": "شمارش آذر", "item_id": [str(it.id) for it in items],
         "counted_qty": counted, "unit_valuation": valuation, "action": action},
    )


@pytest.mark.django_db
def test_stock_count_review_then_post(client, manager_user):
    from apps.inventory.models import StockCount

    biz, items = _count_env(manager_user)
    client.force_login(manager_user)
    assert "انبارگردانی" in client.get(reverse("inventory:stock_count_list")).content.decode()
    html = _count_post(client, items, ["۸", "", ""], ["", "", ""], "review").content.decode()
    assert "بازبینی انبارگردانی" in html and "۱۰ ← ۸" in html and "کسری ۲" in html
    assert not StockCount.objects.filter(business=biz).exists()
    resp = _count_post(client, items, ["۸", "", ""], ["", "", ""], "post")
    assert resp.status_code == 302
    line = StockCount.objects.get(business=biz).lines.get()
    assert line.system_qty_milli == 10_000 and line.diff_qty_milli == -2_000


@pytest.mark.django_db
def test_stock_count_surplus_needs_valuation_and_rejects_comma(client, manager_user):
    from apps.inventory.models import StockCount

    biz, items = _count_env(manager_user)
    client.force_login(manager_user)
    html = _count_post(client, items, ["", "3", ""], ["", "", ""], "review").content.decode()
    assert "ارزش واحد را وارد کنید" in html and 'value="post" disabled' in html
    html = _count_post(client, items, ["", "1,5", ""], ["", "", ""], "review").content.decode()
    assert "برای اعشار از ممیز «٫» یا نقطه استفاده کنید" in html and 'value="1,5"' in html
    html = _count_post(client, items, ["", "", ""], ["", "", ""], "review").content.decode()
    assert "دست‌کم برای یک کالا" in html
    resp = _count_post(client, items, ["", "3", ""], ["", "۵۰٬۰۰۰", ""], "post")
    assert resp.status_code == 302
    line = StockCount.objects.get(business=biz).lines.get()
    assert line.unit_valuation_rial == 500_000 and line.diff_qty_milli == 3_000


# --------------------------------------------------------------------------- manual journal (5b-9)
def _journal_post(client, debits, credits, action, date="1405/09/12"):
    return client.post(
        reverse("ledger:entry_create"),
        {"effective_date_jalali": date, "description": "اجارهٔ آذر", "line_account": ["6102", "1105"],
         "line_debit": debits, "line_credit": credits, "line_description": ["", ""], "action": action},
    )


@pytest.mark.django_db
def test_manual_journal_review_then_post_in_toman(client, manager_user):
    from apps.ledger.models import JournalEntry

    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = _journal_post(client, ["۱۰۰٬۰۰۰", ""], ["", "۹۰٬۰۰۰"], "review").content.decode()
    assert "سند تراز نیست" in html and 'value="post" disabled' in html
    html = _journal_post(client, ["۱۰۰٬۰۰۰", ""], ["", "۱۰۰٬۰۰۰"], "review").content.decode()
    assert "بازبینی سند دستی" in html and "۱۰۰٬۰۰۰" in html and "سند تراز نیست" not in html
    assert not JournalEntry.objects.filter(description="اجارهٔ آذر").exists()
    resp = _journal_post(client, ["۱۰۰٬۰۰۰", ""], ["", "۱۰۰٬۰۰۰"], "post")
    assert resp.status_code == 302
    entry = JournalEntry.objects.get(description="اجارهٔ آذر")
    assert sorted((ln.account.code, ln.debit, ln.credit) for ln in entry.lines.all()) == [
        ("1105", 0, 1_000_000), ("6102", 1_000_000, 0)
    ]


@pytest.mark.django_db
def test_manual_journal_errors_keep_rows(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = _journal_post(client, ["۵۰", "۵۰"], ["۵۰", ""], "review").content.decode()
    assert "ردیف ۱: فقط یکی از بدهکار یا بستانکار را پر کنید" in html
    html = _journal_post(client, ["۱۲۳٬۰۰۰", ""], ["", "۱۲۳٬۰۰۰"], "review", date="1405/13/40").content.decode()
    assert "تاریخ سند نامعتبر است" in html
    rows = json.loads(re.search(r'<script id="journal-rows" type="application/json">(.*?)</script>', html, re.S).group(1))
    assert [r["debit"] for r in rows] == ["۱۲۳٬۰۰۰", ""] and rows[1]["credit"] == "۱۲۳٬۰۰۰"


# --------------------------------------------------------------------------- opening balance (5b-9)
def _opening_post(client, customer, cash, action):
    return client.post(
        reverse("treasury:opening_balance"),
        {"effective_date_jalali": "1405/09/01", "description": "شروع کار", "action": action,
         "line_kind": ["cash_bank", "party"], "line_target": [str(cash.id), str(customer.id)],
         "line_party_mode": ["ar", "ar"], "line_direction": ["debit", "debit"], "line_qty": ["", ""],
         "line_amount": ["۵۰۰٬۰۰۰", "۲۰۰٬۰۰۰"], "line_description": ["", ""]},
    )


@pytest.mark.django_db
def test_opening_review_then_post(client, manager_user):
    from apps.treasury.models import OpeningBatch

    biz, customer, service, cash, bank = _cash_env(manager_user)
    client.force_login(manager_user)
    html = _opening_post(client, customer, cash, "review").content.decode()
    assert "بازبینی اطلاعات اول دوره" in html and "طلب ما از او" in html
    assert "بستانکار ۷۰۰٬۰۰۰" in html
    assert not OpeningBatch.objects.filter(business=biz).exists()
    resp = _opening_post(client, customer, cash, "post")
    assert resp.status_code == 302
    batch = OpeningBatch.objects.get(business=biz)
    assert batch.status == OpeningBatch.STATUS_POSTED
    assert sorted(batch.lines.values_list("amount_rial", flat=True)) == [2_000_000, 5_000_000]
    page = client.get(reverse("treasury:opening_balance")).content.decode()
    assert "ثبت شده است" in page and "معکوس کردن اطلاعات اول دوره" in page
    html = _opening_post(client, customer, cash, "review").content.decode()
    assert "قبلاً ثبت شده است" in html


@pytest.mark.django_db
def test_opening_form_errors_are_persian_and_keep_rows(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    client.force_login(manager_user)
    resp = client.post(
        reverse("treasury:opening_balance"),
        {"effective_date_jalali": "1405/09/01", "action": "review", "line_kind": ["inventory"], "line_target": [""],
         "line_party_mode": ["ar"], "line_direction": ["debit"], "line_qty": ["1,5"], "line_amount": ["۳۰۰"], "line_description": [""]},
    )
    html = resp.content.decode()
    assert "ردیف ۱: موجودی کالا را انتخاب کنید" in html and 'id="opening-rows"' in html

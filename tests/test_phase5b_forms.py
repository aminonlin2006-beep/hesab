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

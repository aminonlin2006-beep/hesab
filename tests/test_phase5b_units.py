"""Phase 5b-10 – Fix-25: quantity and price in the unit chosen on the invoice line."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse


def _env(manager_user):
    from apps.commerce.services import create_party
    from apps.core.models import BusinessMembership
    from apps.core.types import jalali_to_gregorian
    from apps.inventory.models import Item
    from apps.inventory.services import create_item, ensure_default_warehouse
    from apps.ledger.services import create_fiscal_year, seed_default_coa

    biz = BusinessMembership.objects.get(user=manager_user).business
    seed_default_coa(biz, manager_user)
    create_fiscal_year(
        business=biz, name="۱۴۰۵", start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"), actor=manager_user,
    )
    ensure_default_warehouse(biz)
    vendor = create_party(business=biz, name="پخش کارتنی", is_customer=False, is_vendor=True, actor=manager_user)
    item = create_item(
        business=biz, item_type=Item.TYPE_GOODS, code="CT-1", name="آب معدنی", actor=manager_user,
        unit_conversions=[("کارتن", 12_000), ("بسته", 1_500)],
    )
    return biz, vendor, item


def _purchase(biz, vendor, item, user, *, qty, price, unit):
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian

    return post_invoice(
        business=biz, invoice_type="purchase", effective_date=jalali_to_gregorian("1405/09/01"), party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=qty, unit_price_rial=price, unit_name=unit)], actor=user,
    )


@pytest.mark.django_db
def test_two_cartons_of_twelve(manager_user):
    from apps.inventory.models import StockMovement

    biz, vendor, item = _env(manager_user)
    inv = _purchase(biz, vendor, item, manager_user, qty=2_000, price=1_200_000, unit="کارتن")
    line = inv.lines.get()
    assert line.gross_amount_rial == 2_400_000 and inv.net_total_rial == 2_400_000
    assert line.qty_milli == 24_000 and line.unit_price_rial == 100_000
    assert line.qty_in_unit_milli == 2_000 and line.unit_price_in_unit_rial == 1_200_000
    assert (line.display_qty_milli, line.display_unit, line.display_unit_price_rial) == (2_000, "کارتن", 1_200_000)
    assert sum(StockMovement.objects.filter(item=item).values_list("qty_milli", flat=True)) == 24_000


@pytest.mark.django_db
def test_base_unit_line_keeps_old_numbers(manager_user):
    biz, vendor, item = _env(manager_user)
    line = _purchase(biz, vendor, item, manager_user, qty=5_000, price=100_000, unit="").lines.get()
    assert (line.qty_milli, line.unit_price_rial, line.gross_amount_rial) == (5_000, 100_000, 500_000)
    assert (line.qty_in_unit_milli, line.unit_price_in_unit_rial, line.display_unit) == (5_000, 100_000, "عدد")


@pytest.mark.django_db
def test_inexact_conversion_is_rejected(manager_user):
    biz, vendor, item = _env(manager_user)
    with pytest.raises(ValidationError, match="دقیق نیست"):
        _purchase(biz, vendor, item, manager_user, qty=1, price=1_000, unit="بسته")
    with pytest.raises(ValidationError, match="تعریف نشده"):
        _purchase(biz, vendor, item, manager_user, qty=1_000, price=1_000, unit="پالت")


@pytest.mark.django_db
def test_draft_in_cartons_posts_with_same_amounts(manager_user):
    from apps.commerce.services import InvoiceLineInput, create_draft_invoice, post_invoice
    from apps.core.types import jalali_to_gregorian

    biz, vendor, item = _env(manager_user)
    draft = create_draft_invoice(
        business=biz, invoice_type="purchase", effective_date=jalali_to_gregorian("1405/09/01"), party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=2_000, unit_price_rial=1_200_000, unit_name="کارتن")], actor=manager_user,
    )
    inv = post_invoice(business=biz, actor=manager_user, draft_invoice=draft)
    line = inv.lines.get()
    assert (line.qty_milli, line.gross_amount_rial, line.qty_in_unit_milli) == (24_000, 2_400_000, 2_000)


@pytest.mark.django_db
def test_item_search_lists_units(client, manager_user):
    biz, vendor, item = _env(manager_user)
    client.force_login(manager_user)
    res = client.get(reverse("commerce:item_search"), {"q": "آب", "type": "purchase"}).json()["results"][0]
    assert [u["name"] for u in res["units"]] == ["", "بسته", "کارتن"]
    assert res["units"][2]["label"] == "کارتن (۱۲ عدد)"


def _form_post(client, vendor, item, action, unit="کارتن"):
    return client.post(
        reverse("commerce:invoice_create"),
        {"invoice_type": "purchase", "effective_date_jalali": "1405/09/12", "party_id": str(vendor.id),
         "invoice_discount": "", "direct_cost": "", "description": "", "line_item": [str(item.id)],
         "line_expense_account": [""], "line_unit": [unit], "line_qty": ["2"], "line_price": ["۱۲۰٬۰۰۰"],
         "line_discount": [""], "line_description": [""], "action": action},
    )


@pytest.mark.django_db
def test_invoice_form_in_cartons_review_and_post(client, manager_user):
    from apps.commerce.models import Invoice

    biz, vendor, item = _env(manager_user)
    client.force_login(manager_user)
    html = _form_post(client, vendor, item, "review").content.decode()
    assert "۲ کارتن" in html and "۲۴۰٬۰۰۰" in html and "۰ ← ۲۴" in html
    assert 'name="line_unit" value="کارتن"' in html
    assert _form_post(client, vendor, item, "post").status_code == 302
    line = Invoice.objects.get(business=biz, invoice_type="purchase").lines.get()
    assert (line.qty_milli, line.gross_amount_rial) == (24_000, 2_400_000)


@pytest.mark.django_db
def test_return_is_typed_in_original_unit(client, manager_user):
    from apps.commerce.models import Invoice

    biz, vendor, item = _env(manager_user)
    purch = _purchase(biz, vendor, item, manager_user, qty=2_000, price=1_200_000, unit="کارتن")
    line = purch.lines.get()
    client.force_login(manager_user)
    form = client.get(reverse("commerce:invoice_return", args=[purch.id])).content.decode()
    assert "قابل برگشت: ۲ کارتن" in form

    def post(action):
        return client.post(
            reverse("commerce:invoice_return", args=[purch.id]),
            {"effective_date_jalali": "1405/09/12", "reference_line_id": [str(line.id)], "return_qty": ["1"],
             "refunded_direct_cost": "", "description": "", "action": action},
        )

    assert "۲۴ ← ۱۲" in post("review").content.decode()
    assert post("post").status_code == 302
    ret = Invoice.objects.get(business=biz, invoice_type="purchase_return").lines.get()
    assert (ret.qty_milli, ret.net_amount_rial, ret.display_qty_milli, ret.display_unit) == (12_000, 1_200_000, 1_000, "کارتن")

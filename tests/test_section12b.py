"""Section 12-B: edit of posted documents, quick add, descriptions, shipping, back button.

The automatic set-off (P-26) was dropped by the owner: one balance per person is enough.
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env


def _form(party, rows, **extra):
    data = {
        "invoice_type": "sales",
        "sale_mode": "credit",
        "financial_account_id": "",
        "effective_date_jalali": "1405/09/12",
        "party_id": str(party.id),
        "line_item": [str(r[0].id) for r in rows],
        "line_expense_account": ["" for _ in rows],
        "line_unit": ["" for _ in rows],
        "line_qty": [r[1] for r in rows],
        "line_price": [r[2] for r in rows],
        "line_discount": ["" for _ in rows],
        "line_description": [r[3] for r in rows],
        "action": "post",
    }
    data.update(extra)
    return data


def _goods(biz):
    from apps.inventory.models import Item

    return Item.objects.filter(business=biz, item_type=Item.TYPE_GOODS).order_by("code").first()


@pytest.mark.django_db
def test_same_item_twice_with_descriptions_shipping_and_print(client, manager_user):
    from apps.commerce.models import Invoice

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    client.force_login(manager_user)
    resp = client.post(
        reverse("commerce:invoice_create"),
        _form(
            customer,
            [(service, "2", "۵۰٬۰۰۰", "جعبهٔ زرد"), (service, "1", "۶۰٬۰۰۰", "جعبهٔ سبز")],
            description="تحویل درب باغ",
            ship_driver_name="آقای کریمی",
            ship_driver_phone="۰۹۱۲۳۴۵۶۷۸۹",
            ship_vehicle="نیسان",
            ship_destination="اهواز",
        ),
    )
    assert resp.status_code == 302, resp.content.decode()[:2000]
    inv = Invoice.objects.get(business=biz, status="posted")
    assert inv.lines.count() == 2
    assert sorted(inv.lines.values_list("description", flat=True)) == ["جعبهٔ زرد", "جعبهٔ سبز"]
    assert inv.shipping == {"driver_name": "آقای کریمی", "driver_phone": "09123456789", "vehicle": "نیسان", "destination": "اهواز"}
    printed = client.get(reverse("commerce:invoice_print", args=[inv.id])).content.decode()
    for text in ("جعبهٔ زرد", "جعبهٔ سبز", "تحویل درب باغ", "آقای کریمی", "نیسان", "اهواز", "حمل بار"):
        assert text in printed
    detail = client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode()
    assert "اهواز" in detail and f"edit={inv.id}" in detail


@pytest.mark.django_db
def test_edit_invoice_replaces_it_and_keeps_settlement(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.commerce.previews import party_ledger_balance
    from apps.treasury.allocations import get_invoice_open_balance

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    client.force_login(manager_user)
    # cash sale: invoice + receipt + settlement
    resp = client.post(
        reverse("commerce:invoice_create"),
        _form(customer, [(service, "2", "۵۰٬۰۰۰", "قدیمی")], sale_mode="cash", financial_account_id=str(cash.id)),
    )
    assert resp.status_code == 302
    old = Invoice.objects.get(business=biz, status="posted")
    assert get_invoice_open_balance(old)["open_balance"] == 0

    form = client.get(reverse("commerce:invoice_create"), {"edit": old.id}).content.decode()
    assert "ویرایش فاکتور" in form and f'name="replaces_id" value="{old.id}"' in form

    resp = client.post(
        reverse("commerce:invoice_create"),
        _form(customer, [(service, "3", "۵۰٬۰۰۰", "اصلاح‌شده")], replaces_id=str(old.id)),
    )
    assert resp.status_code == 302, resp.content.decode()[:2000]
    old.refresh_from_db()
    new = Invoice.objects.get(business=biz, status="posted")
    assert old.status == "reversed" and new.replaces_id == old.id
    # the old cash receipt (1,000,000 rial) now settles the new 1,500,000 invoice
    assert get_invoice_open_balance(new)["open_balance"] == 500_000
    assert party_ledger_balance(biz, customer.id) == 500_000
    detail = client.get(reverse("commerce:invoice_detail", args=[old.id])).content.decode()
    assert "ویرایش‌شده در" in detail
    # sending the same form again does not reverse anything twice
    again = client.post(
        reverse("commerce:invoice_create"),
        _form(customer, [(service, "3", "۵۰٬۰۰۰", "اصلاح‌شده")], replaces_id=str(old.id),
              idempotency_key=new.idempotency_key),
    )
    assert again.status_code == 302 and Invoice.objects.filter(business=biz, status="posted").count() == 1


@pytest.mark.django_db
def test_edit_receipt_moves_settlement(client, manager_user):
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian
    from apps.treasury.allocations import get_invoice_open_balance
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import allocate_amount, post_cash_transaction

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    inv = post_invoice(
        business=biz, invoice_type="sales", effective_date=jalali_to_gregorian("1405/09/01"), party=customer,
        lines=[InvoiceLineInput(item=service, qty_milli=1_000, unit_price_rial=5_000_000)], actor=manager_user,
    )
    rec = post_cash_transaction(
        business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=jalali_to_gregorian("1405/09/02"),
        amount_rial=2_000_000, financial_account=cash, party=customer, actor=manager_user,
    )
    allocate_amount(business=biz, source_type="cash_tx", source_id=rec.id, target_type="invoice",
                    target_id=inv.id, amount_rial=2_000_000, actor=manager_user)
    client.force_login(manager_user)
    assert f"edit={rec.id}" in client.get(reverse("treasury:tx_detail", args=[rec.id])).content.decode()
    form = client.get(reverse("treasury:tx_create"), {"edit": rec.id}).content.decode()
    assert "ویرایش سند" in form and "۲۰۰٬۰۰۰" in form
    resp = client.post(
        reverse("treasury:tx_create"),
        {
            "tx_type": "receipt", "effective_date_jalali": "1405/09/02", "amount": "۳۰۰٬۰۰۰", "method": "cash",
            "financial_account_id": str(cash.id), "party_id": str(customer.id), "description": "اصلاح",
            "replaces_id": str(rec.id), "action": "post",
        },
    )
    assert resp.status_code == 302, resp.content.decode()[:2000]
    rec.refresh_from_db()
    assert rec.status == "reversed"
    assert get_invoice_open_balance(inv)["open_balance"] == 2_000_000  # 5m − 3m


@pytest.mark.django_db
def test_quick_add_person_and_item(client, manager_user):
    from apps.commerce.models import Party
    from apps.inventory.models import Item

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    client.force_login(manager_user)
    resp = client.post(reverse("commerce:party_quick_create"), {"name": "باغ نارنج"})
    assert resp.status_code == 200
    party = Party.objects.get(business=biz, name="باغ نارنج")
    assert resp.json()["id"] == party.id
    resp = client.post(reverse("commerce:item_quick_create"), {"name": "انگور یاقوتی", "type": "sales"})
    assert resp.status_code == 200, resp.content.decode()
    item = Item.objects.get(business=biz, name="انگور یاقوتی")
    assert item.item_type == Item.TYPE_GOODS and resp.json()["id"] == item.id and item.code.isdigit()
    assert client.post(reverse("commerce:party_quick_create"), {"name": ""}).status_code == 400
    form = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode()
    assert reverse("commerce:party_quick_create") in form and reverse("commerce:item_quick_create") in form
    assert "توضیح قلم" in form and "اطلاعات حمل بار" in form and "+ شخص جدید" in form


@pytest.mark.django_db
def test_every_page_has_a_back_button(client, manager_user):
    _cash_env(manager_user)
    client.force_login(manager_user)
    for name in ("commerce:party_list", "treasury:tx_list", "reporting:cash_bank", "inventory:item_list"):
        html = client.get(reverse(name)).content.decode()
        assert 'aria-label="بازگشت"' in html, name
    assert 'aria-label="بازگشت"' not in client.get(reverse("core:dashboard")).content.decode().split("<main", 1)[-1]

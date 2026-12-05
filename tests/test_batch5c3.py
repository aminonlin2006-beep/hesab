"""Batch 5-C3: several warehouses — management, transfer slip, invoice/kardex/count per warehouse."""
from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env


def _today():
    from apps.core.types import today_tehran

    return today_tehran()


def _jalali(day):
    from apps.core.types import format_jalali

    return format_jalali(day, persian_digits=False)


def _env(user):
    """Business with goods bought twice (10 @ 1,000 and 10 @ 2,000) into the main warehouse + a 2nd warehouse."""
    from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
    from apps.inventory.models import Item
    from apps.inventory.services import ensure_default_warehouse
    from apps.inventory.transfers import save_warehouse

    biz, customer = _cash_env(user)[:2]
    goods = Item.objects.filter(business=biz, item_type=Item.TYPE_GOODS).order_by("code").first()
    supplier = create_party(business=biz, name="تأمین‌کنندهٔ انبار", is_vendor=True, actor=user)
    for price in (1_000, 2_000):
        post_invoice(business=biz, invoice_type="purchase", effective_date=_today(), party=supplier,
                     lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=price)], actor=user)
    main = ensure_default_warehouse(biz)
    second = save_warehouse(business=biz, actor=user, name="انبار نهالستان")
    return biz, customer, goods, main, second


def _bal(biz, goods, wh):
    from apps.inventory.models import StockBalance

    b = StockBalance.objects.filter(business=biz, item=goods, warehouse=wh).first()
    return (b.qty_milli, b.value_rial) if b else (0, 0)


@pytest.mark.django_db
def test_transfer_moves_stock_at_average_cost_and_reverses(manager_user):
    from apps.inventory.models import StockTransfer
    from apps.inventory.transfers import TransferLineInput, post_stock_transfer, reverse_stock_transfer
    from apps.reporting.integrity import check_integrity

    biz, _customer, goods, main, second = _env(manager_user)
    assert _bal(biz, goods, main) == (20_000, 30_000)
    tr = post_stock_transfer(business=biz, from_warehouse=main, to_warehouse=second, effective_date=_today(),
                             lines=[TransferLineInput(item=goods, qty_milli=4_000)], actor=manager_user,
                             idempotency_key="tr-1")
    assert tr.number and tr.status == StockTransfer.STATUS_POSTED
    assert _bal(biz, goods, main) == (16_000, 24_000)
    assert _bal(biz, goods, second) == (4_000, 6_000)
    assert tr.lines.get().value_rial == 6_000
    assert check_integrity(biz) == []
    # same form sent twice -> the same slip
    again = post_stock_transfer(business=biz, from_warehouse=main, to_warehouse=second, effective_date=_today(),
                                lines=[TransferLineInput(item=goods, qty_milli=4_000)], actor=manager_user,
                                idempotency_key="tr-1")
    assert again.pk == tr.pk and StockTransfer.objects.filter(business=biz).count() == 1

    reverse_stock_transfer(transfer=tr, effective_date=_today(), actor=manager_user)
    tr.refresh_from_db()
    assert tr.status == StockTransfer.STATUS_REVERSED
    assert _bal(biz, goods, main) == (20_000, 30_000) and _bal(biz, goods, second) == (0, 0)
    assert check_integrity(biz) == []
    with pytest.raises(ValidationError):
        reverse_stock_transfer(transfer=tr, effective_date=_today(), actor=manager_user)


@pytest.mark.django_db
def test_transfer_rules(manager_user):
    from apps.inventory.transfers import TransferLineInput, post_stock_transfer, save_warehouse

    biz, _customer, goods, main, second = _env(manager_user)
    for frm, to, qty in ((main, second, 25_000), (main, main, 1_000), (second, main, 1_000)):
        with pytest.raises(ValidationError):
            post_stock_transfer(business=biz, from_warehouse=frm, to_warehouse=to, effective_date=_today(),
                                lines=[TransferLineInput(item=goods, qty_milli=qty)], actor=manager_user)
    # a warehouse that still has stock cannot be switched off; the default one neither
    with pytest.raises(ValidationError):
        save_warehouse(business=biz, actor=manager_user, name=main.name, warehouse=main, is_active=False)
    post_stock_transfer(business=biz, from_warehouse=main, to_warehouse=second, effective_date=_today(),
                        lines=[TransferLineInput(item=goods, qty_milli=1_000)], actor=manager_user)
    with pytest.raises(ValidationError):
        save_warehouse(business=biz, actor=manager_user, name=second.name, warehouse=second, is_active=False)
    # make the second one default
    save_warehouse(business=biz, actor=manager_user, name=second.name, warehouse=second, make_default=True)
    main.refresh_from_db()
    second.refresh_from_db()
    assert second.is_default and not main.is_default


@pytest.mark.django_db
def test_invoice_in_second_warehouse_and_return_follows_it(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.commerce.services import _invoice_warehouse
    from apps.inventory.transfers import TransferLineInput, post_stock_transfer
    from apps.reporting.integrity import check_integrity

    biz, customer, goods, main, second = _env(manager_user)
    post_stock_transfer(business=biz, from_warehouse=main, to_warehouse=second, effective_date=_today(),
                        lines=[TransferLineInput(item=goods, qty_milli=5_000)], actor=manager_user)
    client.force_login(manager_user)
    form = client.get(reverse("commerce:invoice_create") + "?type=sales").content.decode()
    assert 'name="warehouse_id"' in form and "انبار نهالستان" in form
    resp = client.post(reverse("commerce:invoice_create"), {
        "invoice_type": "sales", "sale_mode": "credit", "effective_date_jalali": _jalali(_today()),
        "party_id": str(customer.id), "warehouse_id": str(second.id),
        "line_item": [str(goods.id)], "line_expense_account": [""], "line_unit": [""], "line_qty": ["2"],
        "line_price": ["5000"], "line_discount": [""], "line_description": [""], "action": "post",
    })
    assert resp.status_code == 302, resp.content.decode()[:3000]
    inv = Invoice.objects.get(business=biz, invoice_type="sales")
    assert inv.warehouse_id == second.id
    assert _bal(biz, goods, second)[0] == 3_000 and _bal(biz, goods, main)[0] == 15_000
    assert _invoice_warehouse(biz, None, inv) == second
    detail = client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode()
    assert "انبار نهالستان" in detail
    kardex = client.get(reverse("inventory:item_kardex", args=[goods.id]) + f"?wh={second.id}")
    assert kardex.status_code == 200 and "انبار نهالستان" in kardex.content.decode()
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_warehouse_and_transfer_pages(client, manager_user):
    from apps.inventory.models import StockTransfer, Warehouse

    biz, _customer, goods, main, _second = _env(manager_user)
    client.force_login(manager_user)
    page = client.get(reverse("inventory:warehouse_list"))
    assert page.status_code == 200 and "انبار نهالستان" in page.content.decode()
    resp = client.post(reverse("inventory:warehouse_list"), {"name": "انبار مزرعه"})
    assert resp.status_code == 302
    farm = Warehouse.objects.get(business=biz, name="انبار مزرعه")

    page = client.get(reverse("inventory:transfer_list"))
    assert page.status_code == 200 and "انتقال‌های قبلی" in page.content.decode()
    data = {"from_wh": str(main.id), "to_wh": str(farm.id), "effective_date_jalali": _jalali(_today()),
            "idempotency_key": "page-tr", "item_id": [str(goods.id)], "qty": ["۳"], "action": "review"}
    review = client.post(reverse("inventory:transfer_list"), data).content.decode()
    assert "بازبینی پیش از ثبت" in review and not StockTransfer.objects.filter(business=biz).exists()
    data["action"] = "post"
    resp = client.post(reverse("inventory:transfer_list"), data)
    assert resp.status_code == 302
    tr = StockTransfer.objects.get(business=biz)
    assert _bal(biz, goods, farm)[0] == 3_000
    detail = client.get(reverse("inventory:transfer_detail", args=[tr.id])).content.decode()
    assert "انبار مزرعه" in detail and "حذف این انتقال" in detail
    counts = client.get(reverse("inventory:stock_count_list") + f"?wh={farm.id}").content.decode()
    assert "شمارش کدام انبار؟" in counts
    client.post(reverse("inventory:transfer_reverse", args=[tr.id]), {"effective_date_jalali": _jalali(_today())})
    tr.refresh_from_db()
    assert tr.status == StockTransfer.STATUS_REVERSED and _bal(biz, goods, farm)[0] == 0

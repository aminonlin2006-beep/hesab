"""Batch 5-C: full-history import from another program (one Excel workbook, many sheets)."""
from __future__ import annotations

import io

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env


def _workbook(edit=None) -> bytes:
    from openpyxl import load_workbook

    from apps.reporting.history_import import history_template_bytes

    wb = load_workbook(io.BytesIO(history_template_bytes()))
    if edit:
        edit(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.django_db
def test_history_sample_dry_run_then_commit(manager_user):
    from apps.commerce.models import Invoice, Party
    from apps.reporting.history_import import commit_history, stage_history
    from apps.reporting.models import ImportBatch
    from apps.treasury.allocations import get_invoice_open_balance
    from apps.treasury.models import CashTransaction, Cheque

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    data = _workbook()
    batch = stage_history(business=biz, file_name="old.xlsx", file_bytes=data, actor=manager_user)
    summary = batch.preview_summary
    assert summary["errors"] == [], summary["errors"]
    assert summary["can_commit"] and summary["counts"]["invoices"] == 3 and summary["counts"]["cheques"] == 2
    # the dry run left nothing behind
    assert not Invoice.objects.filter(business=biz).exists()
    assert not Party.objects.filter(business=biz, name="علی رضایی").exists()

    batch = commit_history(batch=batch, actor=manager_user)
    assert batch.status == ImportBatch.STATUS_COMMITTED
    sale = Invoice.objects.get(business=biz, invoice_type="sales")
    purchases = Invoice.objects.filter(business=biz, invoice_type="purchase").order_by("effective_date")
    assert purchases.count() == 2 and "شمارهٔ 100" in purchases[0].description
    unit_factor = 10 if biz.display_currency == "toman" else 1
    assert get_invoice_open_balance(sale)["open_balance"] == 50_000 * unit_factor
    assert get_invoice_open_balance(purchases[0])["open_balance"] == 0
    assert Cheque.objects.get(business=biz, kind="received").status == Cheque.ST_CLEARED
    assert Cheque.objects.get(business=biz, kind="issued").status == Cheque.ST_ISSUED
    assert CashTransaction.objects.filter(business=biz, tx_type="expense_cash").count() == 1
    with pytest.raises(Exception):
        stage_history(business=biz, file_name="old.xlsx", file_bytes=data, actor=manager_user)


@pytest.mark.django_db
def test_history_errors_name_sheet_and_row(manager_user):
    from apps.reporting.history_import import stage_history

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)

    def broken(wb):
        wb["فاکتورها"]["E3"] = "NO-SUCH"       # unknown item on row 3
        wb["دریافت و پرداخت"]["A2"] = "قرض"   # unknown kind

    batch = stage_history(business=biz, file_name="bad.xlsx", file_bytes=_workbook(broken), actor=manager_user)
    errors = batch.preview_summary["errors"]
    assert not batch.preview_summary["can_commit"]
    assert any("دریافت و پرداخت" in e and "ردیف ۲" in e for e in errors)

    def unknown_item(wb):
        wb["فاکتورها"]["E3"] = "NO-SUCH"

    batch = stage_history(business=biz, file_name="bad2.xlsx", file_bytes=_workbook(unknown_item), actor=manager_user)
    errors = batch.preview_summary["errors"]
    assert any("فاکتورها" in e and "NO-SUCH" in e for e in errors), errors


@pytest.mark.django_db
def test_history_pages(client, manager_user):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from apps.commerce.models import Invoice

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    client.force_login(manager_user)
    page = client.get(reverse("reporting:history_import"))
    assert page.status_code == 200 and "فایل نمونه" in page.content.decode()
    sample = client.get(reverse("reporting:history_template"))
    assert sample.status_code == 200 and sample.content[:2] == b"PK"
    resp = client.post(reverse("reporting:history_import"),
                       {"history_file": SimpleUploadedFile("h.xlsx", _workbook()), "action": "stage"})
    assert resp.status_code == 302
    page = client.get(resp["Location"]).content.decode()
    assert "آمادهٔ ثبت" in page and not Invoice.objects.filter(business=biz).exists()
    batch_id = resp["Location"].split("batch_id=")[1]
    client.post(reverse("reporting:history_import"), {"batch_id": batch_id, "action": "commit"})
    assert Invoice.objects.filter(business=biz).count() == 3


@pytest.mark.django_db
def test_low_stock_widget_and_contra_balances(client, manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    biz, customer, _service, cash, _bank = _cash_env(manager_user)
    goods = create_item(business=biz, item_type=Item.TYPE_GOODS, code="LOW-1", name="کالای کم", actor=manager_user)
    client.force_login(manager_user)
    resp = client.post(reverse("inventory:item_list"), {"action": "edit", "item_id": goods.id, "name": "کالای کم",
                                                        "default_sale_price": "", "reorder_point": "۵", "is_active": "on"})
    assert resp.status_code == 302
    goods.refresh_from_db()
    assert goods.reorder_point_milli == 5_000
    dash = client.get(reverse("core:dashboard")).content.decode()
    assert "کالای رو به اتمام" in dash and "کالای کم" in dash

    # a customer who paid in advance: 1104 is a credit balance -> listed
    from apps.core.types import today_tehran

    post_cash_transaction(business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=today_tehran(),
                          amount_rial=70_000, financial_account=cash, party=customer, actor=manager_user)
    page = client.get(reverse("reporting:contra_balances")).content.decode()
    assert "حساب‌های خلاف ماهیت" in page and customer.name in page

"""Batch 5-a: settlement reminders on invoices, sample Excel files, expense under «خرید و هزینه»."""
from __future__ import annotations

import datetime
import io

import pytest
from django.urls import reverse

from tests.test_batch3 import _receipt, _sale
from tests.test_phase5b_forms import _cash_env
from tests.test_section12b import _form


def _jalali(day):
    from apps.core.types import format_jalali

    return format_jalali(day, persian_digits=False)


@pytest.mark.django_db
def test_reminder_from_invoice_form_shows_until_paid(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.core.models import Reminder
    from apps.core.types import today_tehran
    from apps.treasury.services import allocate_amount

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    client.force_login(manager_user)
    due = today_tehran() + datetime.timedelta(days=1)
    form = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode()
    assert "قرار تسویه و یادآوری" in form
    resp = client.post(reverse("commerce:invoice_create"), _form(
        customer, [(service, "1", "۵۰٬۰۰۰", "")], remind_date=_jalali(due), remind_days="3", remind_note="قول داده",
    ))
    assert resp.status_code == 302
    inv = Invoice.objects.get(business=biz, status="posted")
    rem = Reminder.objects.get(business=biz, doc_type="invoice", doc_id=inv.id)
    assert rem.due_date == due and rem.days_before == 3 and rem.is_active
    dash = client.get(reverse("core:dashboard")).content.decode()
    assert "یادآوری تسویه" in dash and "قول داده" in dash
    assert "قرار تسویه و یادآوری" in client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode()

    # switched off → gone
    client.post(reverse("core:reminder_set"), {"doc_type": "invoice", "doc_id": inv.id, "due_date_jalali": _jalali(due),
                                               "days_before": "3", "next": "/"})
    rem.refresh_from_db()
    assert not rem.is_active and "یادآوری تسویه" not in client.get(reverse("core:dashboard")).content.decode()

    # on again, then paid → gone
    client.post(reverse("core:reminder_set"), {"doc_type": "invoice", "doc_id": inv.id, "due_date_jalali": _jalali(due),
                                               "days_before": "3", "is_active": "on", "next": "/"})
    assert "یادآوری تسویه" in client.get(reverse("core:dashboard")).content.decode()
    rec = _receipt(biz, customer, cash, manager_user, _jalali(today_tehran()), inv.net_total_rial)
    allocate_amount(business=biz, source_type="cash_tx", source_id=rec.id, target_type="invoice",
                    target_id=inv.id, amount_rial=inv.net_total_rial, actor=manager_user)
    assert "یادآوری تسویه" not in client.get(reverse("core:dashboard")).content.decode()


@pytest.mark.django_db
def test_reminder_not_due_yet_and_no_date_means_none(client, manager_user):
    from apps.core.models import Reminder
    from apps.core.reminders import due_reminders, set_reminder
    from apps.core.types import today_tehran

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user, "1405/09/01", 1_000_000)
    today = today_tehran()
    set_reminder(business=biz, doc_type="invoice", doc_id=inv.id, due_date=today + datetime.timedelta(days=10),
                 days_before=2, actor=manager_user)
    assert due_reminders(biz, today) == []
    assert len(due_reminders(biz, today + datetime.timedelta(days=8))) == 1
    late = due_reminders(biz, today + datetime.timedelta(days=12))
    assert late[0]["days_left"] == -2
    client.force_login(manager_user)
    client.post(reverse("commerce:invoice_create"), _form(customer, [(service, "1", "۵۰٬۰۰۰", "")]))
    assert Reminder.objects.filter(business=biz).count() == 1  # the form without a date adds none


@pytest.mark.django_db
def test_sample_excel_files_and_they_import(client, manager_user):
    from openpyxl import load_workbook

    from apps.reporting.importers import stage_import_file
    from apps.reporting.models import ImportBatch

    biz, *_rest = _cash_env(manager_user)
    client.force_login(manager_user)
    page = client.get(reverse("reporting:imports")).content.decode()
    assert "نمونهٔ اشخاص" in page and "نمونهٔ کالا و خدمات" in page
    for kind in ("parties", "items", "opening_balance"):
        resp = client.get(reverse("reporting:import_template"), {"type": kind})
        assert resp.status_code == 200 and "spreadsheetml" in resp["Content-Type"]
        wb = load_workbook(io.BytesIO(resp.content))
        assert wb.sheetnames == ["داده‌ها", "راهنما"]
        if kind != "opening_balance":
            batch = stage_import_file(business=biz, import_type=kind, file_name=f"{kind}.xlsx",
                                      file_bytes=resp.content, actor=manager_user)
            assert batch.status == ImportBatch.STATUS_STAGED, batch.preview_summary


@pytest.mark.django_db
def test_expense_lives_under_purchase_section(manager_user):
    from apps.core.navigation import build_navigation_context
    from apps.core.permissions import ALL_PERMISSIONS

    biz, *_rest = _cash_env(manager_user)
    ctx = build_navigation_context(set(ALL_PERMISSIONS), business=biz)
    sec = {s["id"]: s for s in ctx["nav_sections"]}
    assert sec["purchase"]["label"] == "خرید و هزینه"
    assert "ثبت هزینه" in [i["label"] for i in sec["purchase"]["items"]]
    assert "ثبت هزینه" not in [i["label"] for i in sec["treasury"]["items"]]

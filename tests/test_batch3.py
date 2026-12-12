"""Batch 3: module registry, simple mode, «حذف/بازگردانی», auto-settlement, print balances, quick add."""
from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env
from tests.test_section12b import _form


def _sale(biz, customer, service, user, day, price_rial):
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian

    return post_invoice(
        business=biz, invoice_type="sales", effective_date=jalali_to_gregorian(day), party=customer,
        lines=[InvoiceLineInput(item=service, qty_milli=1_000, unit_price_rial=price_rial)], actor=user,
    )


def _receipt(biz, customer, cash, user, day, amount):
    from apps.core.types import jalali_to_gregorian
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    return post_cash_transaction(
        business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=jalali_to_gregorian(day),
        amount_rial=amount, financial_account=cash, party=customer, actor=user,
    )


@pytest.mark.django_db
def test_simple_mode_and_module_registry(manager_user):
    from apps.core.doclinks import doc_kind_label
    from apps.core.modules import ModuleSpec, register_module, unregister_module
    from apps.core.navigation import build_navigation_context
    from apps.core.permissions import ALL_PERMISSIONS, PERMISSION_LABELS, all_permissions

    biz, *_rest = _cash_env(manager_user)
    perms = set(ALL_PERMISSIONS)

    def sections(ctx):
        return {s["id"]: [i["label"] for i in s["items"]] for s in ctx["nav_sections"]}

    full = sections(build_navigation_context(perms, business=biz))
    assert "accounting" in full and "سایر دریافت و پرداخت" in full["treasury"]
    assert "استرداد وجه" not in full["treasury"]  # payments route to refunds by themselves
    assert "واریز کارت‌خوان" not in full["bank"]  # card machine goes straight to the bank by default

    biz.simple_mode = True
    simple_ctx = build_navigation_context(perms, business=biz)
    simple = sections(simple_ctx)
    # Phase 5: in simple mode «حسابداری» is readable; only write actions
    # («سند دستی», «سایر دریافت و پرداخت») stay visible-but-locked.
    assert "accounting" in simple
    acc = {s["id"]: s for s in simple_ctx["nav_sections"]}["accounting"]
    assert "locked" not in acc
    assert {i["label"]: i.get("locked", False) for i in acc["items"]}["سند دستی"] is True
    treasury = {s["id"]: s for s in simple_ctx["nav_sections"]}["treasury"]
    assert {i["label"]: i.get("locked", False) for i in treasury["items"]}["سایر دریافت و پرداخت"] is True
    assert "فاکتور فروش" in simple["sales"]

    register_module(ModuleSpec(
        id="crm_test", label="ارتباط با مشتری",
        nav_items=[{"section": "people", "label": "سرنخ‌ها", "url_name": "commerce:party_list", "query": "lead=1", "perm": "view_reports", "icon": "users"}],
        permissions={"crm_test_view": "دیدن سرنخ‌ها"},
        doc_types=[("crm_note", "یادداشت پیگیری", "commerce:party_list")],
    ))
    try:
        assert "سرنخ‌ها" in sections(build_navigation_context(perms, business=biz))["people"]
        biz.modules = {"crm_test": {"enabled": True, "section": "sales"}}  # merged into another section
        moved = sections(build_navigation_context(perms, business=biz))
        assert "سرنخ‌ها" in moved["sales"] and "سرنخ‌ها" not in moved["people"]
        biz.modules = {"crm_test": {"enabled": False}}
        off = sections(build_navigation_context(perms, business=biz))
        assert all("سرنخ‌ها" not in items for items in off.values())
        assert "crm_test_view" in all_permissions() and PERMISSION_LABELS["crm_test_view"] == "دیدن سرنخ‌ها"
        assert doc_kind_label("crm_note") == "یادداشت پیگیری"
    finally:
        unregister_module("crm_test")


@pytest.mark.django_db
def test_settings_mode_view_locks_accounting_menu(client, manager_user):
    biz, *_rest = _cash_env(manager_user)
    client.force_login(manager_user)
    assert "تراز آزمایشی" in client.get(reverse("core:dashboard")).content.decode()
    settings_page = client.get(reverse("core:settings")).content.decode()
    assert "حالت ساده" in settings_page and "تسویهٔ خودکار" in settings_page
    resp = client.post(reverse("core:settings_mode"), {"simple_mode": "on", "auto_settle": "on"})
    assert resp.status_code == 302
    biz.refresh_from_db()
    assert biz.simple_mode and biz.auto_settle
    # Phase 3 (§1.3): in simple mode «حسابداری» stays on the dashboard as
    # a locked tile with the reason, instead of disappearing.
    html = client.get(reverse("core:dashboard")).content.decode()
    assert "تراز آزمایشی" in html
    assert "با خاموش‌کردن حالت ساده در تنظیمات فعال می‌شود" in html


@pytest.mark.django_db
def test_auto_settle_fifo_only_when_on(manager_user, django_capture_on_commit_callbacks):
    from apps.treasury.allocations import get_invoice_open_balance
    from apps.treasury.models import Allocation

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    a = _sale(biz, customer, service, manager_user, "1405/09/01", 1_000_000)
    b = _sale(biz, customer, service, manager_user, "1405/09/02", 1_000_000)
    with django_capture_on_commit_callbacks(execute=True):
        off = _receipt(biz, customer, cash, manager_user, "1405/09/03", 300_000)
    assert not Allocation.objects.filter(business=biz, source_id=off.id).exists()  # switched off: as before

    biz.auto_settle = True
    biz.save(update_fields=["auto_settle"])
    with django_capture_on_commit_callbacks(execute=True):
        _receipt(biz, customer, cash, manager_user, "1405/09/04", 1_200_000)
    # oldest first: 300k + 1.2m = 1.5m → invoice A fully, B half
    assert get_invoice_open_balance(a)["open_balance"] == 0
    assert get_invoice_open_balance(b)["open_balance"] == 500_000


@pytest.mark.django_db
def test_delete_invoice_moves_payment_and_restore(client, manager_user, django_capture_on_commit_callbacks):
    from apps.treasury.allocations import get_invoice_open_balance
    from apps.treasury.services import allocate_amount

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    biz.auto_settle = True
    biz.save(update_fields=["auto_settle"])
    a = _sale(biz, customer, service, manager_user, "1405/09/01", 1_000_000)
    rec = _receipt(biz, customer, cash, manager_user, "1405/09/01", 1_000_000)
    allocate_amount(business=biz, source_type="cash_tx", source_id=rec.id, target_type="invoice",
                    target_id=a.id, amount_rial=1_000_000, actor=manager_user)
    b = _sale(biz, customer, service, manager_user, "1405/09/02", 600_000)
    client.force_login(manager_user)

    detail = client.get(reverse("commerce:invoice_detail", args=[a.id])).content.decode()
    assert "حذف فاکتور" in detail and "بله، حذف شود" in detail and "معکوس" not in detail
    with django_capture_on_commit_callbacks(execute=True):
        resp = client.post(reverse("commerce:invoice_reverse", args=[a.id]),
                           {"effective_date_jalali": "۱۴۰۵/۰۹/۰۱", "reason": "حذف توسط کاربر"})
    assert resp.status_code == 302
    a.refresh_from_db()
    assert a.status == "reversed" and a.reversal_date == a.effective_date
    assert get_invoice_open_balance(b)["open_balance"] == 0  # the freed receipt settled invoice B

    listed = client.get(reverse("commerce:invoice_list"), {"type": "sales"}).content.decode()
    assert reverse("commerce:invoice_detail", args=[a.id]) not in listed and "حذف‌شده‌ها" in listed
    deleted = client.get(reverse("commerce:invoice_list"), {"type": "sales", "show": "deleted"}).content.decode()
    assert reverse("commerce:invoice_detail", args=[a.id]) in deleted and "حذف‌شده" in deleted

    detail = client.get(reverse("commerce:invoice_detail", args=[a.id])).content.decode()
    assert f"copy={a.id}" in detail and "بازگردانی" in detail
    form = client.get(reverse("commerce:invoice_create"), {"type": "sales", "copy": a.id})
    assert form.status_code == 200 and 'name="replaces_id" value=""' in form.content.decode()


@pytest.mark.django_db
def test_payment_to_customer_with_credit_becomes_refund(client, manager_user):
    from apps.treasury.models import CashTransaction

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    _receipt(biz, customer, cash, manager_user, "1405/09/01", 1_000_000)  # advance, no invoice
    client.force_login(manager_user)
    resp = client.post(reverse("treasury:tx_create"), {
        "tx_type": "payment", "effective_date_jalali": "1405/09/02", "amount": "۵۰٬۰۰۰", "method": "cash",
        "financial_account_id": str(cash.id), "party_id": str(customer.id), "description": "", "action": "post",
        "confirm_warnings": "true",
    })
    assert resp.status_code == 302, resp.content.decode()[:2000]
    tx = CashTransaction.objects.filter(business=biz).order_by("-id").first()
    assert tx.tx_type == CashTransaction.TX_CUSTOMER_REFUND and tx.amount_rial == 500_000


@pytest.mark.django_db
def test_titles_print_balances_and_post_print(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.commerce.previews import invoice_party_balances
    from apps.core.doclinks import doc_title
    from apps.core.types import to_persian_digits

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    first = _sale(biz, customer, service, manager_user, "1405/09/01", 1_000_000)
    second = _sale(biz, customer, service, manager_user, "1405/09/02", 600_000)
    title = doc_title("invoice_sales", second.id)
    assert title.startswith("فاکتور فروش") and to_persian_digits(second.number) in title and customer.name in title
    assert doc_title("invoice_sales_reversal", second.id).startswith("حذفِ ")
    assert invoice_party_balances(first) == {"before": 0, "before_side": "تسویه", "after": 1_000_000, "after_side": "بدهکار"}
    assert invoice_party_balances(second) == {"before": 1_000_000, "before_side": "بدهکار", "after": 1_600_000, "after_side": "بدهکار"}

    client.force_login(manager_user)
    printed = client.get(reverse("commerce:invoice_print", args=[second.id])).content.decode()
    assert "ماندهٔ قبلی" in printed and "ماندهٔ جدید" in printed and "(بدهکار)" in printed

    resp = client.post(reverse("commerce:invoice_create"), _form(customer, [(service, "1", "۵۰٬۰۰۰", "")], action="post_print"))
    newest = Invoice.objects.filter(business=biz, status="posted").order_by("-id").first()
    assert resp.status_code == 302 and resp["Location"] == reverse("commerce:invoice_print", args=[newest.id])


@pytest.mark.django_db
def test_item_code_is_optional_and_quick_add_visible(client, manager_user):
    from apps.inventory.models import Item

    biz, *_rest = _cash_env(manager_user)
    client.force_login(manager_user)
    resp = client.post(reverse("inventory:item_list"), {
        "action": "create", "item_type": "goods", "code": "", "name": "کالای بی‌کد", "base_unit": "عدد",
        "default_sale_price": "۱۰٬۰۰۰", "is_integer_only": "on",
    })
    assert resp.status_code == 302
    item = Item.objects.get(business=biz, name="کالای بی‌کد")
    assert item.code.isdigit()
    page = client.get(reverse("inventory:item_list")).content.decode()
    assert "+ بیشتر" in page and 'placeholder="خودکار"' in page
    form = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode()
    assert "+ شخص جدید" in form and "به‌عنوان شخص جدید" in form and "به‌عنوان کالای جدید" in form

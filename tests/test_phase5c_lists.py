"""Phase 5c-1 – list pages: cards on phones, table on desktop, filters, inline edit."""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env


def _sale(biz, customer, service, user, amount=5_000_000):
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian

    return post_invoice(
        business=biz, invoice_type="sales", effective_date=jalali_to_gregorian("1405/09/01"), party=customer,
        lines=[InvoiceLineInput(item=service, qty_milli=1_000, unit_price_rial=amount)], actor=user,
    )


@pytest.mark.django_db
def test_invoice_list_cards_chips_and_search(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_list"), {"type": "sales"}).content.decode()
    assert customer.name in html and "۵۰۰٬۰۰۰ تومان" in html
    assert reverse("commerce:invoice_detail", args=[inv.id]) in html
    assert 'aria-current="page"' in html and "برگشت از خرید" in html
    assert "+ فاکتور فروش" in html and "+ فاکتور خرید" not in html
    assert customer.name not in client.get(reverse("commerce:invoice_list"), {"type": "purchase"}).content.decode().split("<main", 1)[1]


@pytest.mark.django_db
def test_tx_list_groups_and_no_old_form(client, manager_user):
    from apps.core.types import jalali_to_gregorian
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    biz, customer, service, cash, bank = _cash_env(manager_user)
    _sale(biz, customer, service, manager_user)
    tx = post_cash_transaction(
        business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=jalali_to_gregorian("1405/09/02"),
        amount_rial=2_000_000, financial_account=cash, party=customer, actor=manager_user,
    )
    client.force_login(manager_user)
    url = reverse("treasury:tx_detail", args=[tx.id])
    assert url in client.get(reverse("treasury:tx_list"), {"group": "receipt"}).content.decode()
    assert url not in client.get(reverse("treasury:tx_list"), {"group": "payment"}).content.decode()
    assert url in client.get(reverse("treasury:tx_list"), {"q": customer.name}).content.decode()
    assert client.post(reverse("treasury:tx_list"), {"tx_type": "receipt"}).status_code == 405


@pytest.mark.django_db
def test_party_list_balance_and_edit(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    _sale(biz, customer, service, manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:party_list"), {"role": "customer"}).content.decode()
    assert "۵۰۰٬۰۰۰ تومان بدهکار" in html
    edit_url = f"?edit={customer.id}"
    assert edit_url in html
    form = client.get(reverse("commerce:party_list"), {"edit": customer.id}).content.decode()
    assert f'value="{customer.name}"' in form and 'name="action" value="edit"' in form
    resp = client.post(
        reverse("commerce:party_list"),
        {"action": "edit", "party_id": customer.id, "name": customer.name, "is_customer": "on", "is_active": "off"},
    )
    assert resp.status_code == 302
    customer.refresh_from_db()
    assert customer.is_active is False


@pytest.mark.django_db
def test_item_list_price_in_toman_and_filters(client, manager_user):
    from apps.inventory.models import Item

    biz, customer, service, cash, bank = _cash_env(manager_user)
    client.force_login(manager_user)
    resp = client.post(
        reverse("inventory:item_list"),
        {"action": "create", "item_type": "goods", "code": "۷۷۰", "name": "چای سبز", "base_unit": "بسته",
         "default_sale_price": "۱۵۰٬۰۰۰", "is_integer_only": "on"},
        follow=True,  # the success message is shown here, not on the next page
    )
    assert resp.status_code == 200 and "«چای سبز» با کد" in resp.content.decode()
    item = Item.objects.get(business=biz, code="770")
    assert item.default_sale_price == 1_500_000
    html = client.get(reverse("inventory:item_list"), {"kind": "service"}).content.decode()
    assert service.name in html and "چای سبز" not in html
    assert "۱۵۰٬۰۰۰ تومان" in client.get(reverse("inventory:item_list"), {"q": "چای"}).content.decode()
    assert "ذخیرهٔ مشخصات" in client.get(reverse("inventory:item_list"), {"edit": item.id}).content.decode()


@pytest.mark.django_db
def test_account_and_entry_lists(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    _sale(biz, customer, service, manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("treasury:account_list"), {"edit": bank.id}).content.decode()
    assert f'value="{bank.name}"' in html and 'value="allow_with_warning"' in html
    html = client.get(reverse("ledger:entry_list"), {"status": "posted"}).content.decode()
    assert "سند ۱" in html and "۵۰۰٬۰۰۰ تومان" in html
    assert "سند ۱" not in client.get(reverse("ledger:entry_list"), {"status": "draft"}).content.decode().split("<main", 1)[1]


def test_audit_event_labels():
    from apps.core.listing import audit_event_label

    assert audit_event_label("invoice_posted") == "فاکتور: ثبت قطعی"
    assert audit_event_label("cash_tx_reverse_rejected") == "سند دریافت و پرداخت — رد شد"
    assert audit_event_label("financial_account_policy_changed") == "پرداخت بیش از مانده: تغییر کرد"
    assert audit_event_label("login") == "ورود به برنامه"
    assert audit_event_label("something_new") == "something_new"


@pytest.mark.django_db
def test_viewer_sees_lists_without_create_buttons(client, viewer_user):
    client.force_login(viewer_user)
    for name in ("commerce:invoice_list", "treasury:tx_list", "commerce:party_list", "inventory:item_list", "treasury:account_list"):
        html = client.get(reverse(name)).content.decode()
        assert "+ " not in html.split("<main", 1)[1].split("</main>", 1)[0], name


# --------------------------------------------------------------------------- 5c-2: details and print
def _receipt(biz, customer, cash, user, amount):
    from apps.core.types import jalali_to_gregorian
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    return post_cash_transaction(
        business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=jalali_to_gregorian("1405/09/02"),
        amount_rial=amount, financial_account=cash, party=customer, actor=user,
    )


@pytest.mark.django_db
def test_settle_receipt_in_toman_and_invoice_shows_it(client, manager_user):
    from apps.treasury.models import Allocation

    biz, customer, service, cash, bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user)
    tx = _receipt(biz, customer, cash, manager_user, 2_000_000)
    client.force_login(manager_user)
    html = client.get(reverse("treasury:tx_detail", args=[tx.id])).content.decode()
    assert "تسویه با فاکتورها" in html and f'value="invoice:{inv.id}"' in html and 'value="۲۰۰٬۰۰۰"' in html
    assert "به حروف: دو میلیون ریال" not in html and "دویست هزار تومان" in html
    resp = client.post(reverse("treasury:tx_allocate", args=[tx.id]), {"target_spec": f"invoice:{inv.id}", "amount": "۱۵۰٬۰۰۰"})
    assert resp.status_code == 302
    alloc = Allocation.objects.get(business=biz, source_id=tx.id)
    assert alloc.amount_rial == 1_500_000
    detail = client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode()
    assert "دریافت‌ها" in detail and "دریافت از مشتری" in detail and "۳۵۰٬۰۰۰ تومان" in detail
    assert "معکوس کردن کامل فاکتور" in detail and "پانصد هزار تومان" in detail


@pytest.mark.django_db
def test_entry_detail_links_source_and_print_page(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("ledger:entry_detail", args=[inv.journal_entry_id])).content.decode()
    assert reverse("commerce:invoice_detail", args=[inv.id]) in html and "فاکتور مبدأ" in html
    assert "معکوس کردن این سند" not in html  # system-made: reversed from the invoice page
    printed = client.get(reverse("commerce:invoice_print", args=[inv.id])).content.decode()
    assert "صورتحساب داخلی — غیرمالیاتی" in printed and "پانصد هزار تومان" in printed and "window.print()" in printed


@pytest.mark.django_db
def test_reverse_from_detail_with_persian_date(client, manager_user):
    from apps.treasury.models import CashTransaction

    biz, customer, service, cash, bank = _cash_env(manager_user)
    tx = _receipt(biz, customer, cash, manager_user, 1_000_000)
    client.force_login(manager_user)
    html = client.get(reverse("treasury:tx_detail", args=[tx.id])).content.decode()
    assert "معکوس کردن این سند" in html and "تأیید و معکوس" in html
    resp = client.post(reverse("treasury:tx_reverse", args=[tx.id]), {"effective_date_jalali": "۱۴۰۵/۰۹/۰۳", "reason": "اشتباه"})
    assert resp.status_code == 302
    tx.refresh_from_db()
    assert tx.status == CashTransaction.STATUS_REVERSED

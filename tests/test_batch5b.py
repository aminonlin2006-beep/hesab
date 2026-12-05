"""Batch 5-B: cheques, combined receipt/payment, petty cash and daily cash count, per-member limits.

Every test also runs check_integrity (conftest), which now includes cheques (Inv-4/7/8/9).
"""
from __future__ import annotations

import datetime

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from tests.test_batch3 import _receipt, _sale
from tests.test_phase5b_forms import _cash_env
from tests.test_section12b import _form


def _today():
    from apps.core.types import today_tehran

    return today_tehran()


def _jalali(day):
    from apps.core.types import format_jalali

    return format_jalali(day, persian_digits=False)


def _gl(biz, code, party=None):
    from django.db.models import Sum

    from apps.ledger.models import JournalLine

    qs = JournalLine.objects.filter(journal_entry__business=biz, account__code=code,
                                    journal_entry__status__in=("posted", "reversed"))
    if party is not None:
        qs = qs.filter(dimension_id=party.id)
    agg = qs.aggregate(d=Sum("debit"), c=Sum("credit"))
    return int(agg["d"] or 0) - int(agg["c"] or 0)


def _supplier(biz, user, name="تأمین‌کنندهٔ چک"):
    from apps.commerce.services import create_party

    return create_party(business=biz, name=name, is_vendor=True, actor=user)


def _fund_bank(biz, bank, user, amount):
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    return post_cash_transaction(business=biz, tx_type=CashTransaction.TX_OWNER_CONTRIBUTION, effective_date=_today(),
                                 amount_rial=amount, financial_account=bank, actor=user)


def _receive(biz, party, user, amount, serial="123456", due=None):
    from apps.treasury.cheques import register_cheque

    return register_cheque(business=biz, kind="received", party=party, amount_rial=amount, serial=serial,
                           due_date=due or _today() + datetime.timedelta(days=30), effective_date=_today(),
                           bank_name="ملی", actor=user)


@pytest.mark.django_db
def test_received_cheque_settles_invoice_then_clears_into_bank(manager_user):
    from apps.treasury.allocations import get_invoice_open_balance, get_party_unused_credit_1104
    from apps.treasury.cheques import change_cheque_status
    from apps.treasury.models import Allocation, Cheque
    from apps.treasury.services import allocate_amount, get_financial_account_balance

    biz, customer, service, _cash, bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user, _jalali(_today()), 3_000_000)
    ch = _receive(biz, customer, manager_user, 3_000_000)
    assert ch.status == Cheque.ST_IN_HAND and ch.number == 1
    assert _gl(biz, "1109", customer) == 3_000_000
    assert _gl(biz, "1104", customer) == 0  # invoice 3m debit, cheque 3m credit
    assert get_party_unused_credit_1104(biz, customer) == 3_000_000

    allocate_amount(business=biz, source_type=Allocation.SOURCE_CHEQUE_IN, source_id=ch.id, target_type="invoice",
                    target_id=inv.id, amount_rial=3_000_000, actor=manager_user)
    assert get_invoice_open_balance(inv)["open_balance"] == 0

    change_cheque_status(cheque=ch, action="clear", effective_date=_today(), financial_account=bank, actor=manager_user)
    ch.refresh_from_db()
    assert ch.status == Cheque.ST_CLEARED and ch.financial_account_id == bank.id
    assert _gl(biz, "1109", customer) == 0
    assert get_financial_account_balance(bank) == 3_000_000
    assert get_invoice_open_balance(inv)["open_balance"] == 0  # still settled after clearing


@pytest.mark.django_db
def test_bounced_cheque_restores_debt_and_releases_settlement(manager_user):
    from apps.ledger.models import FiscalYear
    from apps.reporting.services import party_balances_report, party_statement_report
    from apps.treasury.allocations import get_invoice_open_balance
    from apps.treasury.cheques import change_cheque_status
    from apps.treasury.models import Allocation, Cheque
    from apps.treasury.services import allocate_amount

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user, _jalali(_today()), 1_000_000)
    ch = _receive(biz, customer, manager_user, 1_000_000)
    allocate_amount(business=biz, source_type=Allocation.SOURCE_CHEQUE_IN, source_id=ch.id, target_type="invoice",
                    target_id=inv.id, amount_rial=1_000_000, actor=manager_user)
    change_cheque_status(cheque=ch, action="bounce", effective_date=_today(), actor=manager_user)
    ch.refresh_from_db()
    assert ch.status == Cheque.ST_BOUNCED
    assert get_invoice_open_balance(inv)["open_balance"] == 1_000_000
    assert not Allocation.objects.filter(source_type="cheque_in", source_id=ch.id, status="active").exists()
    assert _gl(biz, "1104", customer) == 1_000_000 and _gl(biz, "1109", customer) == 0

    fy = FiscalYear.objects.get(business=biz)
    row = next(r for r in party_balances_report(fiscal_year=fy)["rows"] if r["party"].id == customer.id)
    assert row["ar_balance"] == 1_000_000
    st = party_statement_report(fiscal_year=fy, party=customer)
    assert [r["doc_type"] for r in st["rows"]].count("cheque") == 2
    assert st["ending_ar"] == 1_000_000

    with pytest.raises(ValidationError):
        change_cheque_status(cheque=ch, action="clear", effective_date=_today(), actor=manager_user)


@pytest.mark.django_db
def test_endorsed_cheque_pays_supplier_and_its_bounce_reopens_both(manager_user):
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.inventory.models import Item
    from apps.inventory.services import create_item
    from apps.treasury.allocations import get_invoice_open_balance, get_party_unused_debit_2101
    from apps.treasury.cheques import change_cheque_status
    from apps.treasury.models import Allocation, Cheque
    from apps.treasury.services import allocate_amount

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    supplier = _supplier(biz, manager_user)
    goods = create_item(business=biz, item_type=Item.TYPE_GOODS, code="CHQ-G", name="کالای چک", actor=manager_user)
    purchase = post_invoice(business=biz, invoice_type="purchase", effective_date=_today(), party=supplier,
                            lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=2_000_000)],
                            actor=manager_user)
    ch = _receive(biz, customer, manager_user, 2_000_000, serial="777")
    change_cheque_status(cheque=ch, action="endorse", effective_date=_today(), endorsee=supplier, actor=manager_user)
    ch.refresh_from_db()
    assert ch.status == Cheque.ST_ENDORSED and ch.endorsee_id == supplier.id
    assert _gl(biz, "2101", supplier) == 0 and _gl(biz, "1109", customer) == 0
    assert get_party_unused_debit_2101(biz, supplier) == 2_000_000
    allocate_amount(business=biz, source_type=Allocation.SOURCE_CHEQUE_OUT, source_id=ch.id, target_type="invoice",
                    target_id=purchase.id, amount_rial=2_000_000, actor=manager_user)
    assert get_invoice_open_balance(purchase)["open_balance"] == 0

    change_cheque_status(cheque=ch, action="bounce", effective_date=_today(), actor=manager_user)
    ch.refresh_from_db()
    assert ch.status == Cheque.ST_BOUNCED
    assert get_invoice_open_balance(purchase)["open_balance"] == 2_000_000
    assert _gl(biz, "1104", customer) == 0 and _gl(biz, "2101", supplier) == -2_000_000


@pytest.mark.django_db
def test_issued_cheque_passes_from_bank_and_undo(manager_user):
    from apps.treasury.cheques import change_cheque_status, register_cheque, undo_last_cheque_event
    from apps.treasury.models import Cheque, ChequeEvent
    from apps.treasury.services import get_financial_account_balance

    biz, _customer, _service, _cash, bank = _cash_env(manager_user)
    supplier = _supplier(biz, manager_user)
    ch = register_cheque(business=biz, kind="issued", party=supplier, amount_rial=500_000, serial="0099",
                         sayad_id="1234567890123456", due_date=_today(), effective_date=_today(),
                         financial_account=bank, actor=manager_user)
    assert ch.status == Cheque.ST_ISSUED and _gl(biz, "2106", supplier) == -500_000
    # the bank is empty and blocks going negative
    with pytest.raises(ValidationError):
        change_cheque_status(cheque=ch, action="clear", effective_date=_today(), actor=manager_user)
    _fund_bank(biz, bank, manager_user, 800_000)
    change_cheque_status(cheque=ch, action="clear", effective_date=_today(), actor=manager_user)
    ch.refresh_from_db()
    assert ch.status == Cheque.ST_PASSED and get_financial_account_balance(bank) == 300_000

    undo_last_cheque_event(cheque=ch, effective_date=_today(), reason="اشتباه", actor=manager_user)
    ch.refresh_from_db()
    assert ch.status == Cheque.ST_ISSUED and get_financial_account_balance(bank) == 800_000
    undo_last_cheque_event(cheque=ch, effective_date=_today(), reason="اشتباه", actor=manager_user)
    ch.refresh_from_db()
    assert ch.status == Cheque.ST_DELETED
    assert ChequeEvent.objects.filter(cheque=ch, status="reversed").count() == 2
    assert _gl(biz, "2106", supplier) == 0 and _gl(biz, "2101", supplier) == 0

    with pytest.raises(ValidationError):
        register_cheque(business=biz, kind="received", party=supplier, amount_rial=1, serial="1",
                        sayad_id="123", due_date=_today(), effective_date=_today(), actor=manager_user)


@pytest.mark.django_db
def test_cheque_pages_and_due_reminder(client, manager_user):
    from apps.treasury.models import Cheque

    biz, customer, _service, _cash, bank = _cash_env(manager_user)
    client.force_login(manager_user)
    assert client.get(reverse("treasury:cheque_list")).status_code == 200
    form = client.get(reverse("treasury:cheque_create"), {"kind": "received"}).content.decode()
    assert "شمارهٔ چک" in form and "تاریخ سررسید" in form
    data = {"kind": "received", "party_id": str(customer.id), "amount": "۱۰۰٬۰۰۰", "serial": "۵۵۵",
            "due_date_jalali": _jalali(_today() + datetime.timedelta(days=1)), "effective_date_jalali": _jalali(_today()),
            "bank_name": "ملت", "idempotency_key": "chq-test-1"}
    review = client.post(reverse("treasury:cheque_create"), {**data, "action": "review"})
    assert review.status_code == 200 and "بازبینی" in review.content.decode()
    assert not Cheque.objects.filter(business=biz).exists()
    resp = client.post(reverse("treasury:cheque_create"), {**data, "action": "post"})
    ch = Cheque.objects.get(business=biz)
    assert resp.status_code == 302 and resp["Location"].endswith(f"/treasury/cheques/{ch.id}/")
    client.post(reverse("treasury:cheque_create"), {**data, "action": "post"})  # same form twice
    assert Cheque.objects.filter(business=biz).count() == 1
    detail = client.get(reverse("treasury:cheque_detail", args=[ch.id])).content.decode()
    assert "وصول" in detail and "سابقهٔ چک" in detail
    assert "سررسید چک دریافتی" in client.get(reverse("core:dashboard")).content.decode()

    resp = client.post(reverse("treasury:cheque_action", args=[ch.id]),
                       {"action": "clear", "financial_account_id": str(bank.id), "effective_date_jalali": _jalali(_today())})
    ch.refresh_from_db()
    assert resp.status_code == 302 and ch.status == Cheque.ST_CLEARED
    assert "سررسید چک دریافتی" not in client.get(reverse("core:dashboard")).content.decode()
    client.post(reverse("treasury:cheque_undo", args=[ch.id]), {"effective_date_jalali": _jalali(_today())})
    ch.refresh_from_db()
    assert ch.status == Cheque.ST_IN_HAND
    assert "چک‌ها" in client.get(reverse("treasury:account_list")).content.decode()


@pytest.mark.django_db
def test_multi_pay_from_invoice_cash_and_cheque_rows(client, manager_user):
    from apps.commerce.previews import amount_input_text
    from apps.treasury.allocations import get_invoice_open_balance
    from apps.treasury.models import CashTransaction, Cheque

    biz, customer, service, cash, _bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user, _jalali(_today()), 5_000_000)
    unit = biz.display_currency
    client.force_login(manager_user)
    page = client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode()
    assert reverse("treasury:multi_pay") + f"?invoice={inv.id}" in page
    form = client.get(reverse("treasury:multi_pay"), {"invoice": inv.id}).content.decode()
    assert "دریافت ترکیبی" in form
    data = {
        "invoice_id": str(inv.id), "direction": "in", "party_id": str(customer.id),
        "effective_date_jalali": _jalali(_today()), "idempotency_key": "mp-1", "description": "",
        "row_method": ["cash", "cheque"], "row_fa": [str(cash.id), ""],
        "row_amount": [amount_input_text(2_000_000, unit), amount_input_text(3_000_000, unit)],
        "row_serial": ["", "4321"], "row_sayad": ["", ""], "row_bank": ["", "تجارت"],
        "row_due": ["", _jalali(_today() + datetime.timedelta(days=20))],
    }
    review = client.post(reverse("treasury:multi_pay"), {**data, "action": "review"})
    assert review.status_code == 200 and "بازبینی" in review.content.decode()
    resp = client.post(reverse("treasury:multi_pay"), {**data, "action": "post"})
    assert resp.status_code == 302
    assert get_invoice_open_balance(inv)["open_balance"] == 0
    assert CashTransaction.objects.filter(business=biz, tx_type="receipt", status="posted").count() == 1
    assert Cheque.objects.filter(business=biz, kind="received", serial="4321").count() == 1
    client.post(reverse("treasury:multi_pay"), {**data, "action": "post"})  # sent twice: nothing new
    assert CashTransaction.objects.filter(business=biz, tx_type="receipt").count() == 1

    bad = client.post(reverse("treasury:multi_pay"), {**data, "idempotency_key": "mp-2", "row_fa": ["", ""], "action": "post"})
    assert bad.status_code == 200 and "صندوق را انتخاب کنید" in bad.content.decode()


@pytest.mark.django_db
def test_cash_count_shortage_and_delete(client, manager_user):
    from apps.treasury.cash_count import post_cash_count, reverse_cash_count
    from apps.treasury.services import get_financial_account_balance

    biz, customer, _service, cash, _bank = _cash_env(manager_user)
    _receipt(biz, customer, cash, manager_user, _jalali(_today()), 1_000_000)
    count = post_cash_count(business=biz, financial_account=cash, count_date=_today(), counted_rial=900_000,
                            actor=manager_user)
    assert count.system_balance_rial == 1_000_000 and count.difference_rial == -100_000
    assert count.cash_tx.contra_account.code == "6108"
    assert get_financial_account_balance(cash) == 900_000
    even = post_cash_count(business=biz, financial_account=cash, count_date=_today(), counted_rial=900_000,
                           actor=manager_user)
    assert even.difference_rial == 0 and even.cash_tx is None
    reverse_cash_count(count=count, actor=manager_user)
    assert get_financial_account_balance(cash) == 1_000_000
    client.force_login(manager_user)
    page = client.get(reverse("treasury:cash_count_list")).content.decode()
    assert "تسویهٔ روزانهٔ صندوق" in page and "حذف‌شده" in page
    preview = client.post(reverse("treasury:cash_count_list"), {"financial_account_id": str(cash.id),
                                                               "count_date_jalali": _jalali(_today()),
                                                               "counted": "۰", "action": "preview"})
    assert "کسری" in preview.content.decode()


@pytest.mark.django_db
def test_petty_cash_box_and_report(client, manager_user):
    from apps.treasury.models import CashTransaction, FinancialAccount
    from apps.treasury.services import post_cash_transaction

    biz, _customer, _service, cash, _bank = _cash_env(manager_user)
    client.force_login(manager_user)
    client.post(reverse("treasury:account_list"), {"action": "create", "account_type": "petty", "name": "تنخواه کارگاه",
                                                   "holder_name": "رضا"})
    petty = FinancialAccount.objects.get(business=biz, name="تنخواه کارگاه")
    assert petty.account_type == "cash" and petty.is_petty_cash and petty.holder_name == "رضا"
    post_cash_transaction(business=biz, tx_type=CashTransaction.TX_OWNER_CONTRIBUTION, effective_date=_today(),
                          amount_rial=400_000, financial_account=petty, actor=manager_user)
    post_cash_transaction(business=biz, tx_type=CashTransaction.TX_EXPENSE_CASH, effective_date=_today(),
                          amount_rial=150_000, financial_account=petty, contra_account="6104", actor=manager_user)
    page = client.get(reverse("treasury:petty_cash")).content.decode()
    assert "تنخواه کارگاه" in page and "نزد رضا" in page and "حمل‌ونقل و کرایه" in page
    assert "تنخواه کارگاه" in client.get(reverse("treasury:account_list"), {"type": "petty"}).content.decode()
    assert cash.name not in client.get(reverse("treasury:account_list"), {"type": "petty"}).content.decode()


@pytest.mark.django_db
def test_member_limits_boxes_and_sale_price(client, manager_user, operator_user):
    from apps.core.models import BusinessMembership
    from apps.inventory.models import Item
    from apps.inventory.services import create_item
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    biz, customer, _service, cash, bank = _cash_env(manager_user)
    member = BusinessMembership.objects.get(business=biz, user=operator_user)
    client.force_login(manager_user)
    resp = client.post(reverse("core:member_update", args=[member.id]), {
        "name": "اپراتور", "role": "operator", "is_active": "on", "limits_form": "1", "allowed_fa": [str(cash.id)],
    })
    assert resp.status_code == 302
    member.refresh_from_db()
    assert member.allowed_financial_account_ids == [cash.id] and member.can_change_sale_price is False

    with pytest.raises(ValidationError):
        post_cash_transaction(business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=_today(),
                              amount_rial=10_000, financial_account=bank, party=customer, actor=operator_user)
    post_cash_transaction(business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=_today(),
                          amount_rial=10_000, financial_account=cash, party=customer, actor=operator_user)
    # managers are never limited
    post_cash_transaction(business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=_today(),
                          amount_rial=10_000, financial_account=bank, party=customer, actor=manager_user)

    priced = create_item(business=biz, item_type=Item.TYPE_SERVICE, code="SRV-P", name="خدمت قیمت‌دار",
                         default_sale_price=500_000, actor=manager_user)
    from apps.commerce.previews import amount_input_text

    unit = biz.display_currency
    client.force_login(operator_user)
    form = client.get(reverse("treasury:tx_create"), {"tx_type": "receipt"})
    assert bank.name not in form.content.decode()
    wrong = client.post(reverse("commerce:invoice_create"),
                        _form(customer, [(priced, "1", amount_input_text(600_000, unit), "")],
                              effective_date_jalali=_jalali(_today())))
    assert wrong.status_code == 200 and "اجازهٔ تغییر قیمت فروش" in wrong.content.decode()
    right = client.post(reverse("commerce:invoice_create"),
                        _form(customer, [(priced, "1", amount_input_text(500_000, unit), "")],
                              effective_date_jalali=_jalali(_today())))
    assert right.status_code == 302


@pytest.mark.django_db
def test_cheque_navigation_and_doc_links(manager_user):
    from apps.core.doclinks import doc_title, doc_url
    from apps.core.navigation import build_navigation_context
    from apps.core.permissions import ALL_PERMISSIONS
    from apps.treasury.models import ChequeEvent

    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    ctx = build_navigation_context(set(ALL_PERMISSIONS), business=biz)
    sec = {s["id"]: [i["label"] for i in s["items"]] for s in ctx["nav_sections"]}
    assert {"چک‌ها", "تسویهٔ روزانهٔ صندوق", "تنخواه‌ها"} <= set(sec["bank"])
    assert "دریافت ترکیبی" in sec["treasury"]
    ch = _receive(biz, customer, manager_user, 250_000, serial="808")
    ev = ChequeEvent.objects.get(cheque=ch)
    assert doc_url("cheque_event", ev.id) == reverse("treasury:cheque_detail", args=[ch.id])
    assert "۸۰۸" in doc_title("cheque_event", ev.id)

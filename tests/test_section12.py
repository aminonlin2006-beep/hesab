"""Section 12 (owner's requests after phase 5): simple outside, professional inside.

12-0  accounting trail line on detail pages; rarely used actions behind «⋯ بیشتر»
12-1  every report row opens its document; the back arrow returns to the same report
12-2  person statement with one running balance, optional line detail and A4 print
12-3  a person has no customer/vendor role; flags fill themselves from documents
"""

from __future__ import annotations

from urllib.parse import quote

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env


def _d(text):
    from apps.core.types import jalali_to_gregorian

    return jalali_to_gregorian(text)


def _invoice(biz, party, item, user, *, kind="sales", amount=5_000_000, qty=1_000, date="1405/09/01"):
    """Purchases always use a goods item (the service item is only sold in these tests)."""
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.inventory.models import Item

    if kind == "purchase" and item.item_type != Item.TYPE_GOODS:
        item = Item.objects.filter(business=biz, item_type=Item.TYPE_GOODS).order_by("code").first()

    return post_invoice(
        business=biz, invoice_type=kind, effective_date=_d(date), party=party,
        lines=[InvoiceLineInput(item=item, qty_milli=qty, unit_price_rial=amount)], actor=user,
    )


def _person(biz, user, name="آقای رضایی"):
    from apps.commerce.services import create_party

    return create_party(business=biz, name=name, actor=user)


# ---------------------------------------------------------------- 12-3 person without role
@pytest.mark.django_db
def test_person_without_role_buys_and_sells_with_one_balance(client, manager_user):
    from apps.commerce.models import Party
    from apps.commerce.previews import party_ledger_balance
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    biz, _customer, service, cash, _bank = _cash_env(manager_user)
    client.force_login(manager_user)
    resp = client.post(reverse("commerce:party_list"), {"action": "create", "name": "آقای رضایی", "phone": "09120000000"})
    assert resp.status_code == 302
    person = Party.objects.get(business=biz, name="آقای رضایی")
    assert not person.is_customer and not person.is_vendor

    _invoice(biz, person, service, manager_user, kind="sales", amount=10_000_000)
    _invoice(biz, person, service, manager_user, kind="purchase", amount=4_000_000, date="1405/09/05")
    person.refresh_from_db()
    assert person.is_customer and person.is_vendor
    assert party_ledger_balance(biz, person.id) == 6_000_000

    post_cash_transaction(
        business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=_d("1405/09/06"),
        amount_rial=1_000_000, financial_account=cash, party=person, actor=manager_user,
    )
    assert party_ledger_balance(biz, person.id) == 5_000_000

    page = client.get(reverse("commerce:party_list"), {"balance": "debtor"})
    assert person in page.context["parties"]
    assert person not in client.get(reverse("commerce:party_list"), {"balance": "creditor"}).context["parties"]
    html = page.content.decode()
    assert 'name="is_customer"' not in html and 'name="is_vendor"' not in html


@pytest.mark.django_db
def test_walkin_customer_only_on_sales_side(manager_user):
    from django.core.exceptions import ValidationError

    from apps.commerce.services import ensure_walkin_party

    biz, _customer, service, _cash, _bank = _cash_env(manager_user)
    walkin = ensure_walkin_party(biz)
    _invoice(biz, walkin, service, manager_user, kind="sales")
    with pytest.raises(ValidationError):
        _invoice(biz, walkin, service, manager_user, kind="purchase")
    walkin.refresh_from_db()
    assert walkin.is_customer and not walkin.is_vendor


@pytest.mark.django_db
def test_import_person_without_role_columns(manager_user):
    from apps.reporting.importers import _validate_parties_rows

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    rows, errors, _warnings, _cells = _validate_parties_rows(
        biz, [{"نام": "شخص بی‌نقش", "مشتری": "خیر", "تأمین‌کننده": "خیر"}],
        {"name": "نام", "is_customer": "مشتری", "is_vendor": "تأمین‌کننده"},
    )
    assert not errors
    assert rows[0]["is_customer"] is False and rows[0]["is_vendor"] is False


@pytest.mark.django_db
def test_party_adjustment_routes_effect_to_the_right_account(client, manager_user):
    from apps.commerce.previews import party_ledger_balance
    from apps.ledger.models import Account
    from apps.treasury.models import PartyAdjustment

    biz, _customer, service, _cash, _bank = _cash_env(manager_user)
    person = _person(biz, manager_user)
    _invoice(biz, person, service, manager_user, kind="purchase", amount=3_000_000)  # we owe him 3m
    contra = Account.objects.filter(business=biz, code__startswith="61", is_postable=True).order_by("code").first()
    client.force_login(manager_user)
    resp = client.post(
        reverse("treasury:party_adjustment_create"),
        {
            "party_id": str(person.id), "effect": "debit", "amount": "۱۰۰٬۰۰۰", "contra_account_code": contra.code,
            "effective_date_jalali": "1405/09/12", "description": "کسر خسارت", "action": "post",
        },
    )
    assert resp.status_code == 302
    adj = PartyAdjustment.objects.get(business=biz)
    assert (adj.account_code, adj.direction) == ("2101", "decrease")
    assert party_ledger_balance(biz, person.id) == -2_000_000
    form = client.get(reverse("treasury:party_adjustment_create")).content.decode()
    assert 'name="effect"' in form and "به‌عنوان مشتری" not in form


# ---------------------------------------------------------------- 12-0 trail + «⋯ بیشتر»
@pytest.mark.django_db
def test_detail_trail_shows_reversal_and_more_menu(client, manager_user):
    from apps.commerce.services import reverse_invoice
    from apps.ledger.models import JournalEntry

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    inv = _invoice(biz, customer, service, manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode()
    assert "⋯ بیشتر" in html and "معکوس کردن کامل فاکتور" in html
    assert reverse("ledger:entry_detail", args=[inv.journal_entry_id]) in html

    reverse_invoice(invoice=inv, effective_date=_d("1405/09/02"), reason="اشتباه", actor=manager_user)
    rev = JournalEntry.objects.get(reversed_entry_id=inv.journal_entry_id)
    html = client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode()
    assert reverse("ledger:entry_detail", args=[rev.id]) in html and "(معکوس)" in html
    entry = client.get(reverse("ledger:entry_detail", args=[inv.journal_entry_id])).content.decode()
    assert "معکوس‌شده با" in entry and reverse("ledger:entry_detail", args=[rev.id]) in entry


# ---------------------------------------------------------------- 12-1 clickable report rows
@pytest.mark.django_db
def test_report_rows_open_documents_and_back_returns(client, manager_user):
    from apps.inventory.models import Item

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    goods = Item.objects.filter(business=biz, item_type=Item.TYPE_GOODS).order_by("code").first()
    _invoice(biz, customer, goods, manager_user, kind="purchase", amount=1_000_000, qty=5_000, date="1405/09/01")
    inv = _invoice(biz, customer, service, manager_user, date="1405/09/03")
    client.force_login(manager_user)

    stmt_url = reverse("reporting:parties") + f"?section=statement&party_id={customer.id}&date_from=1405/09/01"
    html = client.get(stmt_url).content.decode()
    detail_url = reverse("commerce:invoice_detail", args=[inv.id])
    assert f'data-href="{detail_url}?back=' in html

    back = quote(stmt_url, safe="")
    page = client.get(detail_url + "?back=" + back).content.decode()
    assert 'href="' + stmt_url.replace("&", "&amp;") + '"' in page
    evil = client.get(detail_url + "?back=" + quote("//evil.example/x", safe="")).content.decode()
    assert "evil.example" not in evil

    sp = client.get(reverse("reporting:sales_purchase")).content.decode()
    assert detail_url in sp and reverse("inventory:item_kardex", args=[goods.id]) in sp

    tb4 = client.get(reverse("ledger:report_trial_balance"), {"level": "4"}).content.decode()
    assert f"party_id={customer.id}" in tb4 and reverse("inventory:item_kardex", args=[goods.id]) in tb4
    tb3 = client.get(reverse("ledger:report_trial_balance"), {"level": "3"}).content.decode()
    assert reverse("ledger:report_turnover") + "?account_id=" in tb3
    tb1 = client.get(reverse("ledger:report_trial_balance"), {"level": "1"}).content.decode()
    assert "level=2" in tb1

    journal = client.get(reverse("ledger:report_journal")).content.decode()
    assert reverse("ledger:entry_detail", args=[inv.journal_entry_id]) + "?back=" in journal
    kardex = client.get(reverse("inventory:item_kardex", args=[goods.id])).content.decode()
    assert "purchase #" not in kardex and "فاکتور" in kardex


# ---------------------------------------------------------------- 12-2 detailed statement
@pytest.mark.django_db
def test_statement_single_balance_detail_and_print(client, manager_user):
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import allocate_amount, post_cash_transaction

    biz, _customer, service, cash, _bank = _cash_env(manager_user)
    person = _person(biz, manager_user)
    sale = _invoice(biz, person, service, manager_user, kind="sales", amount=10_000_000)
    _invoice(biz, person, service, manager_user, kind="purchase", amount=4_000_000, date="1405/09/05")
    rec = post_cash_transaction(
        business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=_d("1405/09/10"),
        amount_rial=8_000_000, financial_account=cash, party=person, actor=manager_user,
    )
    allocate_amount(
        business=biz, source_type="cash_tx", source_id=rec.id, target_type="invoice", target_id=sale.id,
        amount_rial=8_000_000, actor=manager_user,
    )
    client.force_login(manager_user)
    base = reverse("reporting:parties") + f"?section=statement&party_id={person.id}"
    summary = client.get(base).content.decode()
    # 10m (بد) → 6m (بد) → 2m (بس): one balance column with its side
    assert "۲۰۰٬۰۰۰ تومان" in summary and ">بس<" in summary
    assert "خدمت نصب —" not in summary and "با ریز اقلام" in summary

    detail = client.get(base + "&detail=1").content.decode()
    assert "خدمت نصب —" in detail and "صندوق فرم" in detail and "تسویهٔ فاکتور فروش" in detail

    pr = client.get(reverse("reporting:party_statement_print", args=[person.id]), {"detail": "1"})
    assert pr.status_code == 200
    html = pr.content.decode()
    assert "امضای آقای رضایی" in html and "ماندهٔ پایان" in html and "بستانکار" in html
    assert "دویست هزار تومان" in html

    xlsx = client.get(base + "&export=csv")
    assert xlsx.status_code == 200

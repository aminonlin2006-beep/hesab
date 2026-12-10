"""List-print fix: person-first rows, explicit sort, print containment.

Covers Bug 1 (document number first, person name faint underneath) for
invoices, cash transactions, cheques, items, parties and the dashboard
"recent docs", the visible ?sort= control with per-list defaults and a
silent fallback for bad values, and Bug 2 (the invoice print table
outside its frame).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.test import RequestFactory
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env, _invoice_env, _post_invoice


def _sale_at(biz, customer, service, user, *, date, amount):
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.core.types import jalali_to_gregorian

    return post_invoice(
        business=biz, invoice_type="sales", effective_date=jalali_to_gregorian(date), party=customer,
        lines=[InvoiceLineInput(item=service, qty_milli=1_000, unit_price_rial=amount)], actor=user,
    )


def _titles(resp):
    return [rec["title"] for rec in resp.context["records"]]


@pytest.mark.django_db
def test_invoice_list_person_first_and_sort(client, manager_user):
    from apps.commerce.services import create_party

    biz, customer, service, cash, bank = _cash_env(manager_user)
    second = create_party(business=biz, name="آناهیتا محمدی", is_customer=True, actor=manager_user)
    _sale_at(biz, customer, service, manager_user, date="1405/09/01", amount=5_000_000)
    _sale_at(biz, second, service, manager_user, date="1405/09/02", amount=1_000_000)
    client.force_login(manager_user)
    url = reverse("commerce:invoice_list")

    # Default: newest first; the person is the row identity, the document
    # type + number is the muted second line, the person is column one.
    resp = client.get(url, {"type": "sales"})
    records = list(resp.context["records"])
    assert resp.context["list_columns"][0] == "شخص"
    assert records[0]["title"] == second.name
    assert records[0]["meta"].startswith("فاکتور فروش")
    assert records[0]["cells"][0] == second.name
    assert records[1]["title"] == customer.name

    # Amount sort, both directions.
    assert _titles(client.get(url, {"type": "sales", "sort": "amount_desc"}))[0] == customer.name
    assert _titles(client.get(url, {"type": "sales", "sort": "amount_asc"}))[0] == second.name
    # Name sort (Persian alphabetical): آناهیتا (ا) before مشتری (م).
    assert _titles(client.get(url, {"type": "sales", "sort": "name"}))[0] == second.name
    # Unknown sort falls back to the default silently (newest first).
    assert _titles(client.get(url, {"type": "sales", "sort": "bogus"}))[0] == second.name
    assert _titles(client.get(url, {"type": "sales", "sort": ""}))[0] == second.name

    # The sort control is visible, keeps its value, and survives in the
    # chip/pagination links.
    html = client.get(url, {"type": "sales", "sort": "amount_desc"}).content.decode()
    assert 'name="sort"' in html and "مرتب‌سازی:" in html
    assert '<option value="amount_desc" selected>' in html
    assert "sort=amount_desc" in html


@pytest.mark.django_db
def test_tx_list_person_first_and_sort(client, manager_user):
    from apps.commerce.services import create_party
    from apps.core.types import jalali_to_gregorian
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    biz, customer, service, cash, bank = _cash_env(manager_user)
    second = create_party(business=biz, name="آناهیتا محمدی", is_customer=True, actor=manager_user)
    post_cash_transaction(
        business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=jalali_to_gregorian("1405/09/01"),
        amount_rial=2_000_000, financial_account=cash, party=customer, actor=manager_user,
    )
    post_cash_transaction(
        business=biz, tx_type=CashTransaction.TX_RECEIPT, effective_date=jalali_to_gregorian("1405/09/02"),
        amount_rial=500_000, financial_account=cash, party=second, actor=manager_user,
    )
    client.force_login(manager_user)
    url = reverse("treasury:tx_list")

    resp = client.get(url)
    records = list(resp.context["records"])
    assert resp.context["list_columns"][0] == "شخص یا حساب"
    assert records[0]["title"] == second.name
    assert records[0]["meta"].startswith("دریافت")
    assert records[0]["cells"][0] == second.name
    assert _titles(client.get(url, {"sort": "amount_asc"}))[0] == second.name
    assert _titles(client.get(url, {"sort": "bogus"}))[0] == second.name


@pytest.mark.django_db
def test_cheque_list_person_first_and_due_sort(client, manager_user):
    from apps.commerce.services import create_party
    from apps.core.types import jalali_to_gregorian
    from apps.treasury.cheques import register_cheque

    biz, customer, service, cash, bank = _cash_env(manager_user)
    second = create_party(business=biz, name="آناهیتا محمدی", is_customer=True, actor=manager_user)
    register_cheque(
        business=biz, kind="received", party=customer, amount_rial=3_000_000, serial="111",
        due_date=jalali_to_gregorian("1405/09/20"), effective_date=jalali_to_gregorian("1405/09/01"),
        actor=manager_user, bank_name="ملت",
    )
    register_cheque(
        business=biz, kind="received", party=second, amount_rial=1_000_000, serial="222",
        due_date=jalali_to_gregorian("1405/09/10"), effective_date=jalali_to_gregorian("1405/09/01"),
        actor=manager_user, bank_name="ملی",
    )
    client.force_login(manager_user)
    url = reverse("treasury:cheque_list")

    # Default: due date, nearest first; the person is the row identity.
    resp = client.get(url)
    records = list(resp.context["records"])
    assert resp.context["list_columns"][0] == "شخص"
    assert records[0]["title"] == second.name
    assert records[0]["cells"][0] == second.name
    assert "دریافتی ۲۲۲" in records[0]["meta"]
    assert records[1]["title"] == customer.name
    # Name sort and the silent fallback.
    assert _titles(client.get(url, {"sort": "name"}))[0] == second.name
    assert _titles(client.get(url, {"sort": "bogus"}))[0] == second.name


@pytest.mark.django_db
def test_item_list_name_first_and_code_sort(client, manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, customer, service, cash, bank = _cash_env(manager_user)
    create_item(business=biz, item_type=Item.TYPE_GOODS, code="2", name="سیب", actor=manager_user)
    create_item(business=biz, item_type=Item.TYPE_GOODS, code="10", name="آلبالو", actor=manager_user)
    client.force_login(manager_user)
    url = reverse("inventory:item_list")

    resp = client.get(url)
    assert resp.context["list_columns"][0] == "نام"
    titles = _titles(resp)
    # Default is name (Persian alphabetical): آلبالو (آ) before سیب (س),
    # and the desktop first cell is the name, like the mobile card.
    assert titles.index("آلبالو") < titles.index("سیب")
    assert list(resp.context["records"])[titles.index("آلبالو")]["cells"][0] == "آلبالو"
    # Code sort keeps the old code-length-then-code order: "2" before "10".
    titles = _titles(client.get(url, {"sort": "code"}))
    assert titles.index("سیب") < titles.index("آلبالو")
    # Unknown sort falls back to the default (name) silently.
    titles = _titles(client.get(url, {"sort": "bogus"}))
    assert titles.index("آلبالو") < titles.index("سیب")


@pytest.mark.django_db
def test_party_list_name_sort_normalises_arabic_letters(client, manager_user):
    from apps.commerce.services import create_party

    biz, customer, service, cash, bank = _cash_env(manager_user)
    # Arabic Kaf/Yeh (كيان) vs Persian Kaf/Yeh (کامران): in C.UTF-8 byte
    # order the Arabic spelling sorts first; after normalisation both
    # start with Persian ک, so کامران (کا…) sorts before کیان (کی…).
    arabic_spelled = create_party(business=biz, name="كيان", is_customer=True, actor=manager_user)
    persian_spelled = create_party(business=biz, name="کامران", is_customer=True, actor=manager_user)
    client.force_login(manager_user)
    url = reverse("commerce:party_list")

    titles = _titles(client.get(url, {"sort": "name"}))
    assert titles.index(persian_spelled.name) < titles.index(arabic_spelled.name)
    titles = _titles(client.get(url))
    assert titles.index(persian_spelled.name) < titles.index(arabic_spelled.name)
    titles = _titles(client.get(url, {"sort": "bogus"}))
    assert titles.index(persian_spelled.name) < titles.index(arabic_spelled.name)


@pytest.mark.django_db
def test_dashboard_recent_docs_person_first(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    inv = _sale_at(biz, customer, service, manager_user, date="1405/09/02", amount=5_000_000)
    client.force_login(manager_user)
    html = client.get(reverse("core:dashboard")).content.decode()
    doc_url = reverse("commerce:invoice_detail", args=[inv.id])
    assert doc_url in html
    segment = html[html.index(doc_url):html.index(doc_url) + 800]
    title = re.search(r"text-\[14px\] font-bold[^>]*>([^<]+)<", segment)
    assert title is not None, segment[:400]
    assert title.group(1).strip() == customer.name
    assert "فاکتور فروش" in segment


@pytest.mark.django_db
def test_invoice_print_table_is_contained(client, manager_user):
    from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
    from apps.core.types import jalali_to_gregorian
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, customer, service, cash, bank = _cash_env(manager_user)
    long_item = create_item(
        business=biz, item_type=Item.TYPE_GOODS, code="LONG-1",
        name="کالای آزمایشی با نام بسیار بسیار بلند برای سنجش سرریز جدول چاپ",
        actor=manager_user,
    )
    # A goods sale needs stock on hand. Stock it with a purchase invoice,
    # not a raw inbound movement: the purchase posts both the stock
    # movement and the 1106 ledger entry, so the Fix-00 invariants hold.
    # (The test's purpose is print-table containment, not inventory policy.)
    vendor = create_party(
        business=biz, name="تأمین‌کنندهٔ چاپ", is_customer=False, is_vendor=True, actor=manager_user,
    )
    post_invoice(
        business=biz, invoice_type="purchase", effective_date=jalali_to_gregorian("1405/09/01"), party=vendor,
        lines=[InvoiceLineInput(item=long_item, qty_milli=1_000, unit_price_rial=123_456_789)],
        actor=manager_user,
    )
    inv = _sale_at(biz, customer, long_item, manager_user, date="1405/09/02", amount=123_456_789)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_print", args=[inv.id])).content.decode()
    assert "invoice-print-table" in html
    assert "invoice-print-frame" in html
    assert "tabular-nums" in html
    assert long_item.name in html
    css = (Path(__file__).resolve().parent.parent / "static" / "css" / "print.css").read_text(encoding="utf-8")
    assert "table-layout: fixed" in css
    assert "max-width: 702px" in css
    assert "overflow-wrap: anywhere" in css


@pytest.mark.django_db
def test_invoice_preview_print_table_is_contained(client, manager_user):
    from apps.commerce.models import Invoice
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, customer, items = _invoice_env(manager_user)
    long_item = create_item(
        business=biz, item_type=Item.TYPE_GOODS, code="LONG-1",
        name="کالای آزمایشی با نام بسیار بسیار بلند برای سنجش سرریز جدول چاپ",
        actor=manager_user,
    )
    client.force_login(manager_user)
    assert Invoice.objects.filter(business=biz).count() == 0
    resp = _post_invoice(
        client, customer, [long_item], date="1405/09/12", prices=["۱۲۳۴۵۶۷۸۹"], qtys=["2"],
        action="preview_print",
    )
    assert resp.status_code == 200, resp.content.decode("utf-8")[:1500]
    html = resp.content.decode("utf-8")
    assert "invoice-print-table" in html
    assert "invoice-print-frame" in html
    assert long_item.name in html
    assert Invoice.objects.filter(business=biz).count() == 0


def _journal_entry(biz, fy, user, *, date, description, debit):
    from apps.core.types import jalali_to_gregorian
    from apps.ledger.models import Account
    from apps.ledger.services import JournalLineInput, post_journal_entry

    # Debit 1105 "سایر دریافتنی‌ها": a plain postable account with no
    # control dimension. (1104 "دریافتنی تجاری" is a control account, so a
    # manual entry on it is forbidden by P-21.)
    return post_journal_entry(
        business=biz, fiscal_year=fy, effective_date=jalali_to_gregorian(date),
        description=description,
        lines=[
            JournalLineInput(
                account=Account.objects.get(business=biz, code="1105"), debit=debit, credit=0,
            ),
            JournalLineInput(account=Account.objects.get(business=biz, code="4201"), debit=0, credit=debit),
        ],
        actor=user,
    )


@pytest.mark.django_db
def test_entry_list_description_first_and_sort(client, manager_user):
    from apps.core.types import jalali_to_gregorian
    from apps.ledger.models import FiscalYear, JournalEntry

    biz, customer, service, cash, bank = _cash_env(manager_user)
    fy = FiscalYear.objects.get(business=biz, name="۱۴۰۵")
    _journal_entry(biz, fy, manager_user, date="1405/09/01", description="شرح سند اول", debit=1_000_000)
    _journal_entry(biz, fy, manager_user, date="1405/09/02", description="شرح سند دوم", debit=5_000_000)
    draft = JournalEntry.objects.create(
        business=biz, fiscal_year=fy, effective_date=jalali_to_gregorian("1405/09/02"),
        description="", status=JournalEntry.STATUS_DRAFT, created_by=manager_user,
    )
    client.force_login(manager_user)
    url = reverse("ledger:entry_list")

    # Default (newest first): the newer entry first; the description is the
    # row title and the number is the muted second line.
    resp = client.get(url)
    records = resp.context["records"]

    def _posted_titles(response):
        # The draft has no number, so the default sort (number desc,
        # nulls last) puts it between the numbered entries of the same
        # date; compare only the posted entries' order.
        return [
            rec["title"]
            for rec in response.context["records"]
            if not rec["url"].endswith(f"/{draft.id}/")
        ]

    assert _posted_titles(resp)[:2] == ["شرح سند دوم", "شرح سند اول"]
    assert records[0]["meta"].startswith("سند ")
    assert records[0]["cells"][0] == "شرح سند دوم"
    assert resp.context["list_columns"] == ["شرح", "شماره", "تاریخ", "نوع سند", "مبلغ"]
    # A draft with no description falls back to the entry role; its number
    # line reads "پیش‌نویس".
    draft_rec = next(rec for rec in records if rec["url"].endswith(f"/{draft.id}/"))
    assert draft_rec["title"] == "اصلی"
    assert draft_rec["meta"] == "سند پیش‌نویس"
    # Date sort, both directions.
    assert _posted_titles(client.get(url, {"sort": "date_asc"}))[:2] == ["شرح سند اول", "شرح سند دوم"]
    # Number sort follows the allocated numbers (first created first).
    assert _posted_titles(client.get(url, {"sort": "number"}))[:2] == ["شرح سند اول", "شرح سند دوم"]
    assert _posted_titles(client.get(url, {"sort": "number_desc"}))[:2] == ["شرح سند دوم", "شرح سند اول"]
    # Amount sort on the annotated debit total.
    assert _posted_titles(client.get(url, {"sort": "amount_desc"}))[:2] == ["شرح سند دوم", "شرح سند اول"]
    assert _posted_titles(client.get(url, {"sort": "amount_asc"}))[:2] == ["شرح سند اول", "شرح سند دوم"]
    # Unknown sort falls back to the default silently (newest first).
    assert _posted_titles(client.get(url, {"sort": "bogus"}))[:2] == ["شرح سند دوم", "شرح سند اول"]
    assert _posted_titles(client.get(url, {"sort": ""}))[:2] == ["شرح سند دوم", "شرح سند اول"]
    # The sort control is visible, keeps its value, and the status chips
    # keep the sort value in their links.
    html = client.get(url, {"sort": "amount_desc"}).content.decode()
    assert 'name="sort"' in html and "مرتب‌سازی:" in html
    assert 'value="amount_desc" selected' in html
    assert "sort=amount_desc" in html


def test_parse_sort_falls_back_on_bad_input():
    from django.test import RequestFactory

    from apps.core.listing import parse_sort

    allowed = {"date_desc": ("جدیدترین اول", ("-id",)), "name": ("نام", ("name",))}
    factory = RequestFactory()
    assert parse_sort(factory.get("/", {"sort": "bogus"}), allowed, "date_desc")[0] == "date_desc"
    assert parse_sort(factory.get("/", {"sort": ""}), allowed, "date_desc")[0] == "date_desc"
    assert parse_sort(factory.get("/"), allowed, "date_desc")[0] == "date_desc"
    assert parse_sort(factory.get("/", {"sort": "name"}), allowed, "date_desc") == ("name", ("نام", ("name",)))
    assert parse_sort(factory.get("/", {"sort": "  name  "}), allowed, "date_desc")[0] == "name"

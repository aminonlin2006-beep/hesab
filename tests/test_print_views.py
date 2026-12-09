"""Phase 2 — detail print views (gem/print-live-search).

New standalone A4 print views share templates/print/base_print.html:
receipt/payment (tx), cheque, kardex, account turnover. The journal
entry and the party adjustment have no dedicated print view — ledger is
protected, so they print the current page (data-hesabb-print) instead.
List rows link to the print view (Q4: print from the list).
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import (
    _adj_post,
    _cash_env,
    _invoice_env,
    _post_cash,
    _post_invoice,
)
from tests.test_ui1_ci_fixes import _login


def _posted_cash_sale(client, manager_user, env=None):
    """A posted cash sale: returns (biz, customer, service, cash, tx)."""
    from apps.treasury.models import CashTransaction

    biz, customer, service, cash, _bank = env or _cash_env(manager_user)
    _login(client, manager_user, biz)
    _post_cash(client, customer, service, mode="cash", account=cash, action="review")
    resp = _post_cash(client, customer, service, mode="cash", account=cash, action="post")
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    return biz, customer, service, cash, CashTransaction.objects.get(business=biz)


def _posted_cheque(client, manager_user, env=None):
    """A posted received cheque: returns (biz, customer, cheque)."""
    from apps.treasury.models import Cheque

    biz, customer, _service, _cash, _bank = env or _cash_env(manager_user)
    _login(client, manager_user, biz)
    data = {
        "kind": "received",
        "party_id": str(customer.id),
        "amount": "۱۰۰٬۰۰۰",
        "serial": "۵۵۵",
        # Review 1 (Major 3): fixed dates inside fiscal year 1405
        # (1405/01/01–1405/12/29) — the test must not depend on the system
        # clock, or it breaks when the date leaves 1405.
        "due_date_jalali": "1405/09/13",
        "effective_date_jalali": "1405/09/12",
        "bank_name": "ملت",
        "idempotency_key": "chq-print-1",
    }
    client.post(reverse("treasury:cheque_create"), {**data, "action": "review"})
    resp = client.post(reverse("treasury:cheque_create"), {**data, "action": "post"})
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    return biz, customer, Cheque.objects.get(business=biz)


@pytest.mark.django_db
def test_tx_print_renders_document(client, manager_user):
    biz, customer, _service, _cash, tx = _posted_cash_sale(client, manager_user)
    html = client.get(reverse("treasury:tx_print", args=[tx.id])).content.decode("utf-8")
    assert tx.get_tx_type_display() in html
    assert customer.name in html
    assert biz.name in html
    assert "به حروف" in html
    assert "data-hesabb-print" in html
    assert reverse("treasury:tx_detail", args=[tx.id]) in html
    assert client.get(reverse("treasury:tx_print", args=[999999])).status_code == 404


@pytest.mark.django_db
def test_cheque_print_renders_document(client, manager_user):
    biz, customer, ch = _posted_cheque(client, manager_user)
    html = client.get(reverse("treasury:cheque_print", args=[ch.id])).content.decode("utf-8")
    assert customer.name in html
    assert "۵۵۵" in html  # serial, Persian digits
    assert "ملت" in html
    assert "سابقهٔ چک" in html
    assert "به حروف" in html
    assert "data-hesabb-print" in html
    assert client.get(reverse("treasury:cheque_print", args=[999999])).status_code == 404


@pytest.mark.django_db
def test_kardex_print_renders_document(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    item = items[0]
    # A posted purchase moves stock in, so the kardex has a row.
    resp = _post_invoice(
        client, customer, [item], date="1405/09/12", prices=["۱۰۰۰"], qtys=["10"],
        action="post", invoice_type="purchase",
    )
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    html = client.get(reverse("inventory:kardex_print", args=[item.id])).content.decode("utf-8")
    assert f"کاردکس {item.name}" in html
    assert biz.name in html
    assert "موجودی پس از حرکت" in html
    assert "data-hesabb-print" in html
    assert reverse("inventory:item_kardex", args=[item.id]) in html


@pytest.mark.django_db
def test_turnover_print_renders_document(client, manager_user):
    biz, _customer, _service, cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:account_turnover_print", args=[cash.id])).content.decode("utf-8")
    assert f"گردش {cash.name}" in html
    assert "مانده قطعی تجمعی" in html
    assert "data-hesabb-print" in html
    assert client.get(reverse("treasury:account_turnover_print", args=[999999])).status_code == 404


@pytest.mark.django_db
def test_detail_pages_link_to_print_views(client, manager_user):
    # One env per test: _cash_env seeds the fiscal year, so a second call
    # for the same business would violate the non-overlapping rule.
    env = _cash_env(manager_user)
    biz, customer, _service, cash, tx = _posted_cash_sale(client, manager_user, env)
    html = client.get(reverse("treasury:tx_detail", args=[tx.id])).content.decode("utf-8")
    assert reverse("treasury:tx_print", args=[tx.id]) in html

    _biz2, _customer2, ch = _posted_cheque(client, manager_user, env)
    html = client.get(reverse("treasury:cheque_detail", args=[ch.id])).content.decode("utf-8")
    assert reverse("treasury:cheque_print", args=[ch.id]) in html

    html = client.get(reverse("treasury:account_turnover", args=[cash.id])).content.decode("utf-8")
    assert reverse("treasury:account_turnover_print", args=[cash.id]) in html


@pytest.mark.django_db
def test_kardex_page_links_to_print_view(client, manager_user):
    biz, _customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("inventory:item_kardex", args=[items[0].id])).content.decode("utf-8")
    assert reverse("inventory:kardex_print", args=[items[0].id]) in html


@pytest.mark.django_db
def test_entry_and_adjustment_details_have_print_button(client, manager_user):
    # The journal entry exists because the cash sale posted one.
    env = _cash_env(manager_user)
    _biz, _customer, _service, _cash, tx = _posted_cash_sale(client, manager_user, env)
    assert tx.journal_entry_id is not None
    html = client.get(reverse("ledger:entry_detail", args=[tx.journal_entry_id])).content.decode("utf-8")
    assert "data-hesabb-print" in html

    from apps.ledger.models import Account

    biz, customer, _service2, _cash2, _bank2 = env
    contra = Account.objects.filter(business=biz, code__startswith="61", is_postable=True, is_active=True).order_by("code").first()
    assert contra is not None
    assert _adj_post(client, customer, contra, "post").status_code == 302
    from apps.treasury.models import PartyAdjustment

    adj = PartyAdjustment.objects.get(business=biz)
    html = client.get(reverse("treasury:party_adjustment_detail", args=[adj.id])).content.decode("utf-8")
    assert "data-hesabb-print" in html


@pytest.mark.django_db
def test_list_rows_link_to_print_views(client, manager_user):
    env = _cash_env(manager_user)
    _biz, customer, _service, cash, tx = _posted_cash_sale(client, manager_user, env)
    html = client.get(reverse("commerce:invoice_list")).content.decode("utf-8")
    assert "/commerce/invoices/" in html and "/print/" in html

    _biz2, _customer2, ch = _posted_cheque(client, manager_user, env)
    html = client.get(reverse("treasury:cheque_list")).content.decode("utf-8")
    assert reverse("treasury:cheque_print", args=[ch.id]) in html

    html = client.get(reverse("treasury:tx_list")).content.decode("utf-8")
    assert reverse("treasury:tx_print", args=[tx.id]) in html

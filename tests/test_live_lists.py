"""Phase 5 — live lists (gem/print-live-search).

The list filter form fires an htmx GET on input (300ms debounce) that swaps
only #hesabb-list-results; the accounts list finally has a search box; the
kardex gains a date-range filter (safe: each movement stores its own
post-movement balance); the audit filter is live; counts/transfers filter
client-side through hesabbClientFilter, which normalises Persian digits.
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env, _invoice_env, _post_invoice
from tests.test_ui1_ci_fixes import _login

LIVE_ATTRS = [
    'hx-trigger="input changed delay:300ms from:input[name=\'q\'], change from:select[name=\'sort\']"',
    'hx-target="#hesabb-list-results"',
    'hx-select="#hesabb-list-results"',
    'hx-push-url="true"',
]


@pytest.mark.django_db
def test_list_filters_form_has_live_search_attributes(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_list")).content.decode("utf-8")
    for attr in LIVE_ATTRS:
        assert attr in html, attr
    assert '<div id="hesabb-list-results">' in html


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name",
    [
        "commerce:party_list",
        "inventory:item_list",
        "ledger:entry_list",
        "treasury:cheque_list",
        "treasury:tx_list",
        "treasury:account_list",
    ],
)
def test_every_list_has_results_wrapper(client, manager_user, url_name):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse(url_name)).content.decode("utf-8")
    assert '<div id="hesabb-list-results">' in html, url_name
    for attr in LIVE_ATTRS:
        assert attr in html, (url_name, attr)


@pytest.mark.django_db
def test_live_search_filters_parties_list(client, manager_user):
    from apps.commerce.services import create_party

    biz, _customer, _items = _invoice_env(manager_user)
    create_party(business=biz, name="مشتری یک", is_customer=True, actor=manager_user)
    create_party(business=biz, name="مشتری دو", is_customer=True, actor=manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("commerce:party_list"), {"q": "یک"}).content.decode("utf-8")
    assert "مشتری یک" in html and "مشتری دو" not in html


@pytest.mark.django_db
def test_accounts_list_search(client, manager_user):
    biz, _customer, _service, cash, bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:account_list")).content.decode("utf-8")
    assert "جست‌وجو با نام یا شمارهٔ حساب" in html
    html = client.get(reverse("treasury:account_list"), {"q": cash.name}).content.decode("utf-8")
    assert cash.name in html and bank.name not in html


@pytest.mark.django_db
def test_kardex_date_filter(client, manager_user):
    biz, customer, items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    item = items[0]
    resp = _post_invoice(
        client, customer, [item], date="1405/09/01", prices=["۱۰۰۰"], qtys=["10"],
        action="post", invoice_type="purchase",
    )
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    base = reverse("inventory:item_kardex", args=[item.id])
    html = client.get(base).content.decode("utf-8")
    assert "۱۴۰۵/۰۹/۰۱" in html
    assert 'name="date_from"' in html and 'name="date_to"' in html
    # A window starting after the movement hides it; the stored
    # post-movement balance means the shown rows stay correct.
    html = client.get(base, {"date_from": "1405/09/05"}).content.decode("utf-8")
    assert "۱۴۰۵/۰۹/۰۱" not in html
    html = client.get(base, {"date_from": "1405/09/01", "date_to": "1405/09/01"}).content.decode("utf-8")
    assert "۱۴۰۵/۰۹/۰۱" in html
    # An invalid date never errors the page.
    assert client.get(base, {"date_from": "not-a-date"}).status_code == 200
    # The print view respects the same window.
    print_url = reverse("inventory:kardex_print", args=[item.id])
    html = client.get(print_url, {"date_from": "1405/09/05"}).content.decode("utf-8")
    assert "۱۴۰۵/۰۹/۰۱" not in html


@pytest.mark.django_db
def test_audit_filter_is_live(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("core:audit_list")).content.decode("utf-8")
    assert "hx-trigger=\"input changed delay:300ms from:input[name='event_type']" in html
    assert client.get(reverse("core:audit_list"), {"event_type": "invoice"}).status_code == 200


@pytest.mark.django_db
def test_counts_and_transfers_use_client_filter(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("inventory:stock_count_list")).content.decode("utf-8")
    assert 'x-data="hesabbClientFilter()"' in html
    assert "matches(" in html
    # The transfer form renders only with >= 2 active warehouses (the page
    # otherwise shows the "need two warehouses" empty state).
    assert client.post(reverse("inventory:warehouse_list"), {"name": "انبار مزرعه"}).status_code == 302
    html = client.get(reverse("inventory:transfer_list")).content.decode("utf-8")
    assert 'x-data="hesabbClientFilter()"' in html
    assert "matches(" in html

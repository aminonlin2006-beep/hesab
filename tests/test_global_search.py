"""Phase 6 — global search + report filter pickers (gem/print-live-search).

One header search across parties, items, invoices, cheques and financial
accounts (grouped, 5 per group, with totals); the report filter bar's
party/account <select>s are comboboxes now (generic hesabbFilterPicker +
the new pickers/accounts/ endpoint). Scoped out on purpose: the account
select in entry_form.html and the party/item/account selects in
opening.html (dynamic rows / many selects — a follow-up, not this branch).
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env, _invoice_env, _post_invoice
from tests.test_print_views import _posted_cheque
from tests.test_ui1_ci_fixes import _login


def _seeded_env(client, manager_user):
    """One env with a posted sales invoice and a posted cheque."""
    env = _cash_env(manager_user)
    biz, customer, service, cash, bank = env
    _login(client, manager_user, biz)
    resp = _post_invoice(
        client, customer, [service], date="1405/09/12", prices=["۵٬۰۰۰٬۰۰۰"], qtys=["1"], action="post",
    )
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    _biz2, _customer2, ch = _posted_cheque(client, manager_user, env)
    return biz, customer, service, cash, bank, ch


@pytest.mark.django_db
def test_global_search_groups(client, manager_user):
    biz, customer, service, cash, _bank, ch = _seeded_env(client, manager_user)
    url = reverse("reporting:global_search")

    parties = client.get(url, {"q": customer.name}).json()
    keys = [g["key"] for g in parties["groups"]]
    assert "parties" in keys and "invoices" in keys
    party_group = next(g for g in parties["groups"] if g["key"] == "parties")
    assert party_group["items"][0]["label"] == customer.name
    assert party_group["items"][0]["url"].endswith(f"party_id={customer.id}")

    items = client.get(url, {"q": service.name}).json()
    assert "items" in [g["key"] for g in items["groups"]]

    cheques = client.get(url, {"q": "ملت"}).json()
    assert "cheques" in [g["key"] for g in cheques["groups"]]
    assert cheques["groups"][0]["items"][0]["url"].endswith(f"/cheques/{ch.id}/")

    accounts = client.get(url, {"q": cash.name}).json()
    assert "accounts" in [g["key"] for g in accounts["groups"]]

    assert client.get(url, {"q": "ا"}).json() == {"groups": [], "total": 0}
    assert client.get(url, {"q": "zzzznomatch"}).json() == {"groups": [], "total": 0}


@pytest.mark.django_db
def test_global_search_requires_login(client):
    assert client.get(reverse("reporting:global_search"), {"q": "test"}).status_code == 302


@pytest.mark.django_db
def test_account_search(client, manager_user):
    biz, _customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    url = reverse("reporting:account_search")
    data = client.get(url, {"q": ""}).json()
    assert data["total"] > 0 and len(data["results"]) <= 20
    assert data["has_more"] == (data["total"] > len(data["results"]))
    assert {"id", "code", "name", "label"} <= set(data["results"][0])
    by_code = client.get(url, {"q": "1105"}).json()
    assert by_code["total"] >= 1 and any(r["code"] == "1105" for r in by_code["results"])


@pytest.mark.django_db
def test_header_search_markup(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("core:dashboard")).content.decode("utf-8")
    assert html.count("hesabbGlobalSearch") >= 2  # desktop header + mobile row
    assert "pickers/search" in html
    assert "جست‌وجوی شخص، کالا، فاکتور، چک، حساب" in html
    assert "جست‌وجوی فاکتور با شماره یا نام شخص" not in html  # the old Enter-only form is gone


@pytest.mark.django_db
def test_report_filter_pickers_markup(client, manager_user):
    biz, _customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("reporting:parties")).content.decode("utf-8")
    assert "hesabbFilterPicker" in html
    # {% url %} renders the path, never the name:
    assert "pickers/parties" in html and "role=customer" in html
    assert 'name="party_id"' in html
    html = client.get(reverse("ledger:report_turnover")).content.decode("utf-8")
    assert "hesabbFilterPicker" in html
    assert "pickers/accounts" in html
    assert 'name="account_id"' in html

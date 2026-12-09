"""Phase 4 — combobox unification (gem/print-live-search).

The invoice form already had the full combobox (searching indicator +
quick-add party/item + «+ شخص جدید» mini-form); the other four forms had
neither. Now hesabbTxForm (the base for tx, cheque, multi-pay and
party-adjustment forms) has the same behavior, and both pickers return
{results, total, has_more} so every dropdown can say «…و N مورد دیگر».
The three dead components (field_select / picker_party / picker_item)
were deleted.
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env, _invoice_env
from tests.test_ui1_ci_fixes import _login


def _many_parties(manager_user, count=25):
    from apps.commerce.services import create_party

    biz, _customer, _items = _invoice_env(manager_user)
    for i in range(count - 1):
        create_party(business=biz, name=f"شخص تست {i:02d}", is_customer=True, actor=manager_user)
    return biz


def _many_items(manager_user, count=23):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, _customer, items = _invoice_env(manager_user)
    for i in range(count - len(items)):
        create_item(business=biz, item_type=Item.TYPE_GOODS, code=f"X-{i:02d}", name=f"کالای تست {i:02d}", actor=manager_user)
    return biz


@pytest.mark.django_db
def test_party_picker_returns_total_and_has_more(client, manager_user):
    biz = _many_parties(manager_user)
    _login(client, manager_user, biz)
    data = client.get(reverse("commerce:party_search"), {"q": "", "role": "customer"}).json()
    assert data["total"] == 25
    assert len(data["results"]) == 20
    assert data["has_more"] is True
    narrow = client.get(reverse("commerce:party_search"), {"q": "شخص تست 01", "role": "customer"}).json()
    assert narrow["total"] == 1 and narrow["has_more"] is False


@pytest.mark.django_db
def test_item_picker_returns_total_and_has_more(client, manager_user):
    biz = _many_items(manager_user)
    _login(client, manager_user, biz)
    data = client.get(reverse("commerce:item_search"), {"q": "", "type": "sales"}).json()
    assert data["total"] == 23
    assert len(data["results"]) == 20
    assert data["has_more"] is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name,kwargs",
    [
        ("treasury:tx_create", {"tx_type": "receipt"}),
        ("treasury:cheque_create", {"kind": "received"}),
        ("treasury:multi_pay", {}),
        ("treasury:party_adjustment_create", {}),
    ],
)
def test_tx_forms_have_unified_combobox(client, manager_user, url_name, kwargs):
    _cash_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse(url_name), kwargs).content.decode("utf-8")
    assert "در حال جست‌وجو…" in html, url_name
    assert "مورد دیگر" in html, url_name
    assert "+ شخص جدید" in html, url_name
    # {% url %} renders the path, never the name:
    assert "pickers/parties/new" in html, url_name
    assert "quickParty()" in html, url_name
    assert "newPartyName" in html, url_name


@pytest.mark.django_db
def test_invoice_form_dropdowns_have_more_footer(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_create")).content.decode("utf-8")
    assert html.count("مورد دیگر") >= 2  # party dropdown + item row dropdown


@pytest.mark.django_db
def test_party_quick_create_feeds_picker(client, manager_user):
    biz, _customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    created = client.post(reverse("commerce:party_quick_create"), {"name": "شخص سریع"}).json()
    assert created["name"] == "شخص سریع"
    data = client.get(reverse("commerce:party_search"), {"q": "شخص سریع", "role": "customer"}).json()
    assert data["total"] == 1 and data["results"][0]["id"] == created["id"]


@pytest.mark.django_db
def test_item_quick_create_still_works_after_picker_shape_change(client, manager_user):
    biz, _customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    created = client.post(
        reverse("commerce:item_quick_create"), {"name": "کالای سریع", "type": "sales"}
    ).json()
    assert created["name"] == "کالای سریع" and created["id"]

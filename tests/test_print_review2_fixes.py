"""CodeRabbit review 2 fixes (PR #4, gem/print-live-search).

One test per verified finding. Server-side behaviour is asserted through
the test client; the JS interaction fixes (blur restore, global-search bump,
aria wiring, saveNewParty selection sync, quick-create key) are pinned by
source-level assertions here and verified at runtime by the local browser
probe.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env, _invoice_env, _post_invoice
from tests.test_print_review1_fixes import _viewer_on
from tests.test_print_views import _posted_cheque
from tests.test_ui1_ci_fixes import _login

JS = Path(__file__).resolve().parent.parent / "static" / "js" / "hesabb_forms.js"


def _js() -> str:
    return JS.read_text(encoding="utf-8")


def _post_purchase(client, customer, item, *, date, qty, warehouse_id=None):
    """A posted purchase invoice (moves stock in) for one item."""
    data = {
        "invoice_type": "purchase",
        "effective_date_jalali": date,
        "party_id": str(customer.id),
        "invoice_discount": "",
        "direct_cost": "",
        "description": "",
        "line_item": [str(item.id)],
        "line_expense_account": [""],
        "line_qty": [qty],
        "line_price": ["۱۰۰۰"],
        "line_discount": [""],
        "line_description": ["خرید"],
        "action": "post",
    }
    if warehouse_id is not None:
        data["warehouse_id"] = str(warehouse_id)
    resp = client.post(reverse("commerce:invoice_create"), data)
    assert resp.status_code == 302, resp.content.decode("utf-8")[:1500]
    return resp


def _two_warehouse_stock(client, manager_user):
    """One item with 10 units in the default warehouse (1405/09/10) and
    5 units in a second warehouse (1405/09/12). Returns
    (biz, customer, item, wh_default, wh_second)."""
    from apps.inventory.models import Warehouse

    biz, customer, items = _invoice_env(manager_user)
    item = items[0]
    _login(client, manager_user, biz)
    wh_default = Warehouse.objects.get(business=biz, is_default=True)
    wh_second = Warehouse.objects.create(business=biz, name="انبار دوم")
    _post_purchase(client, customer, item, date="1405/09/10", qty="10")
    _post_purchase(client, customer, item, date="1405/09/12", qty="5", warehouse_id=wh_second.id)
    return biz, customer, item, wh_default, wh_second


def _print_header(html: str) -> str:
    """The print-only business header rendered by the shared print button."""
    match = re.search(r'<p class="print-only print-header">(.*?)</p>', html, re.S)
    assert match, "print-only business header missing"
    return match.group(1)


# ------------------------------------------------------------------ Major 1


@pytest.mark.django_db
def test_cheque_review_print_shows_business_name(client, manager_user):
    biz, customer, _cheque = _posted_cheque(client, manager_user)
    data = {
        "kind": "received",
        "party_id": str(customer.id),
        "amount": "۱۰۰٬۰۰۰",
        "serial": "۵۵۵",
        "due_date_jalali": "1405/09/13",
        "effective_date_jalali": "1405/09/12",
        "bank_name": "ملت",
        "idempotency_key": "chq-review2-1",
    }
    html = client.post(reverse("treasury:cheque_create"), {**data, "action": "review"}).content.decode("utf-8")
    header = _print_header(html)
    assert biz.name in header


@pytest.mark.django_db
def test_dashboard_print_shows_business_name_and_fiscal_year(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode("utf-8")
    header = _print_header(html)
    assert biz.name in header
    assert "سال مالی" in header
    assert "۱۴۰۵" in header


@pytest.mark.django_db
def test_warehouses_print_shows_business_name(client, manager_user):
    """The shared print button carries the business header on every page
    that uses it — count detail, transfers, warehouses and the chart of
    accounts included (review 2 minor 4)."""
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("inventory:warehouse_list")).content.decode("utf-8")
    assert biz.name in _print_header(html)


# ------------------------------------------------------- Minor: list disclaimer


@pytest.mark.django_db
def test_invoice_list_print_carries_internal_disclaimer(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("commerce:invoice_list")).content.decode("utf-8")
    assert "صورتحساب داخلی — غیرمالیاتی" in html


# ------------------------------------------------------- Minor: contra balances


@pytest.mark.django_db
def test_contra_balances_print_identifies_business_and_date(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("reporting:contra_balances") + "?date_to=1405/09/15").content.decode("utf-8")
    assert biz.name in _print_header(html)
    # The date filter form is screen-only; the printed page states the
    # submitted date instead.
    assert re.search(r'<form[^>]*print:hidden[^>]*>', html)
    assert "تا تاریخ ۱۴۰۵/۰۹/۱۵" in html


# ------------------------------------------------------- Minor: turnover picker


@pytest.mark.django_db
def test_accounts_turnover_picker_shows_search(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:account_list") + "?pick=turnover").content.decode("utf-8")
    assert 'name="q"' in html
    assert 'name="pick" value="turnover"' in html


# ------------------------------------------------------- Minor: mixed digits


@pytest.mark.django_db
def test_account_search_matches_mixed_digit_stored_numbers(client, manager_user):
    """A number saved with mixed Persian/ASCII digits matches an ASCII
    query — matching the query in both digit forms cannot match it."""
    from apps.treasury.models import FinancialAccount

    biz, *_ = _cash_env(manager_user)
    FinancialAccount.objects.create(
        business=biz, account_type=FinancialAccount.TYPE_BANK, name="حساب مخلوط", account_number="۱۲3۴5۶"
    )
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:account_list") + "?q=123456").content.decode("utf-8")
    assert "حساب مخلوط" in html
    # Global search matches it too.
    data = json.loads(client.get(reverse("reporting:global_search") + "?q=123456").content.decode("utf-8"))
    accounts = next((g for g in data["groups"] if g["key"] == "accounts"), None)
    assert accounts is not None
    assert any("حساب مخلوط" in it["label"] for it in accounts["items"])


@pytest.mark.django_db
def test_account_search_keeps_four_digit_suffix_rule_for_viewers(client, manager_user, viewer_user):
    """The mixed-digit fix must not widen the masked-number probe: a viewer
    without view_profit_cost still matches at most the last 4 digits."""
    from apps.treasury.models import FinancialAccount

    biz, *_ = _cash_env(manager_user)
    FinancialAccount.objects.create(
        business=biz, account_type=FinancialAccount.TYPE_BANK, name="حساب مخلوط", account_number="۱۲3۴5۶"
    )
    _viewer_on(biz, viewer_user)
    _login(client, viewer_user, biz)
    html = client.get(reverse("treasury:account_list") + "?q=3456").content.decode("utf-8")
    assert "حساب مخلوط" in html
    html = client.get(reverse("treasury:account_list") + "?q=12345").content.decode("utf-8")
    assert "حساب مخلوط" not in html


# ------------------------------------------------------- Minor: kardex dates


@pytest.mark.django_db
def test_kardex_keeps_valid_date_when_the_other_is_invalid(client, manager_user):
    """date_from stays active when date_to is invalid (and vice versa) —
    one bad date must not discard the other."""
    biz, customer, items = _invoice_env(manager_user)
    item = items[0]
    _login(client, manager_user, biz)
    # Both movements in the default warehouse, on two different dates.
    _post_purchase(client, customer, item, date="1405/09/10", qty="10")
    _post_purchase(client, customer, item, date="1405/09/12", qty="5")
    html = client.get(
        reverse("inventory:item_kardex", args=[item.id]) + "?date_from=1405/09/11&date_to=1405/13/40"
    ).content.decode("utf-8")
    assert "۱۴۰۵/۰۹/۱۲" in html
    assert "۱۴۰۵/۰۹/۱۰" not in html


@pytest.mark.django_db
def test_kardex_warehouse_chips_keep_date_range(client, manager_user):
    biz, customer, item, _wh1, _wh2 = _two_warehouse_stock(client, manager_user)
    html = client.get(
        reverse("inventory:item_kardex", args=[item.id]) + "?date_from=1405/09/01&date_to=1405/09/15"
    ).content.decode("utf-8")
    assert "date_from=1405%2F09%2F01" in html
    assert "date_to=1405%2F09%2F15" in html


# ------------------------------------------------------- Minor: filter picker


@pytest.mark.django_db
def test_filter_picker_restores_label_on_blur_and_has_aria_ids(client, manager_user):
    """Leaving a report filter picker with unconfirmed text restores the
    selected label; the combobox exposes unique list/option ids through
    aria-controls and aria-activedescendant."""
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    # The party page renders the party picker; the turnover report renders
    # the account picker (each page only includes the pickers it passes).
    html = client.get(reverse("reporting:parties")).content.decode("utf-8")
    assert html.count('@blur="restoreLabel()"') == 1
    assert "report-party-options" in html
    html = client.get(reverse("ledger:report_turnover")).content.decode("utf-8")
    assert html.count('@blur="restoreLabel()"') == 1
    assert "report-account-options" in html
    assert ':aria-controls="listId"' in html
    assert ':aria-activedescendant="activeOptionId()"' in html
    js = _js()
    assert "restoreLabel() { this.q = this.value ? this.label : ''; }" in js
    assert "listId: cfg.listId || ''," in js
    assert "activeOptionId()" in js


# ------------------------------------------------------- Minor: global search


@pytest.mark.django_db
def test_global_search_bumps_generation_on_input_and_has_aria_ids(client, manager_user):
    """Every keystroke advances the request generation immediately (the
    fetch stays debounced), so a stale response cannot replace results
    for the current query; each instance owns a unique list id."""
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode("utf-8")
    assert '@input="bump()"' in html
    assert ':aria-controls="listId"' in html
    assert ':aria-activedescendant="activeOptionId()"' in html
    js = _js()
    assert "bump() { this.seq++; this.searching = true; }" in js
    assert "listId: 'hesabb-global-search-' + (window.__hesabbGsSeq" in js


# ------------------------------------------------------- Minor: saveNewParty


def test_save_new_party_rejects_only_changed_selection():
    """The guard captures the selection when the request starts and rejects
    the response only if the selection CHANGED — a party already selected
    at open time (and still selected) does not block applying the new one."""
    js = _js()
    assert js.count("var initialPartyId = this.party.id;") == 2
    assert js.count("this.party.id === initialPartyId") == 2


# ------------------------------------------------------- Minor: chips keep q


@pytest.mark.django_db
def test_account_type_chips_keep_search_query(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:account_list") + "?q=صندوق").content.decode("utf-8")
    # The type chips live in #hesabb-filter-links (the first type=cash link
    # in the page is a navigation link, not a chip).
    links = re.search(r'id="hesabb-filter-links"[^>]*>(.*?)</div>', html, re.S)
    assert links, "filter chip row missing"
    match = re.search(r'href="([^"]*type=cash[^"]*)"', links.group(1))
    assert match, "cash type chip missing"
    assert "q=" in match.group(1)


# ------------------------------------------------------- Minor: deleted filter


@pytest.mark.django_db
def test_tx_live_search_keeps_deleted_filter(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:tx_list") + "?show=deleted&q=x").content.decode("utf-8")
    assert 'name="show" value="deleted"' in html
    html = client.get(reverse("treasury:tx_list") + "?q=x").content.decode("utf-8")
    assert 'name="show" value="deleted"' not in html


# ------------------------------------------------------- Architecture: stock


@pytest.mark.django_db
def test_global_search_item_stock_respects_warehouse_allow_list(client, manager_user, viewer_user):
    """A report reader restricted to one warehouse sees only that
    warehouse's quantity in global search — not the business-wide total."""
    biz, customer, item, wh1, _wh2 = _two_warehouse_stock(client, manager_user)
    _viewer_on(biz, viewer_user, warehouses=[wh1.id])
    _login(client, viewer_user, biz)
    data = json.loads(
        client.get(reverse("reporting:global_search") + "?q=کالای فرم 1").content.decode("utf-8")
    )
    items = next((g for g in data["groups"] if g["key"] == "items"), None)
    assert items is not None
    sub = items["items"][0]["sub"]
    assert "۱۰ عدد" in sub
    assert "۱۵ عدد" not in sub
    # A manager (no limit) still sees the business-wide total.
    _login(client, manager_user, biz)
    data = json.loads(
        client.get(reverse("reporting:global_search") + "?q=کالای فرم 1").content.decode("utf-8")
    )
    items = next((g for g in data["groups"] if g["key"] == "items"), None)
    assert "۱۵ عدد" in items["items"][0]["sub"]


# ------------------------------------------------------- Architecture: quick-create


@pytest.mark.django_db
def test_party_quick_create_retry_with_same_key_returns_same_party(client, manager_user):
    """A lost-response retry with the same request_key returns the
    already-created party instead of a second one; the same key with
    different content is rejected; without a key the endpoint is unchanged."""
    from apps.commerce.models import Party

    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    url = reverse("commerce:party_quick_create")
    key = "3f2a1c9e-1111-2222-3333-444455556666"
    first = client.post(url, {"name": "شخص تکراری", "phone": "09120000000", "request_key": key})
    assert first.status_code == 200, first.content.decode("utf-8")[:500]
    first_id = json.loads(first.content.decode("utf-8"))["id"]
    second = client.post(url, {"name": "شخص تکراری", "phone": "09120000000", "request_key": key})
    assert second.status_code == 200
    assert json.loads(second.content.decode("utf-8"))["id"] == first_id
    assert Party.objects.filter(business=biz, name="شخص تکراری").count() == 1
    changed = client.post(url, {"name": "شخص دیگر", "phone": "09120000000", "request_key": key})
    assert changed.status_code == 400
    assert Party.objects.filter(business=biz, name="شخص دیگر").count() == 0
    plain = client.post(url, {"name": "شخص بدون کلید"})
    assert plain.status_code == 200
    assert Party.objects.filter(business=biz, name="شخص بدون کلید").count() == 1


def test_quick_create_sends_request_key():
    """Both forms send the idempotency key with party quick-creates."""
    js = _js()
    assert js.count("request_key: this.ensureQuickKey(name, '')") == 2
    assert js.count("request_key: this.ensureQuickKey(name, phone)") == 2
    assert "function newQuickKey()" in js

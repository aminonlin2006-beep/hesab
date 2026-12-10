"""CodeRabbit review 1 fixes (PR #4, gem/print-live-search).

One test per verified finding. Server-side behaviour is asserted through
the test client; the JS interaction fixes (stale results, quick-create
guard, filter-picker label, combobox indicator) are pinned by source-level
assertions here and verified at runtime by the local Playwright probe.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.conf import settings
from django.urls import reverse

from apps.core.permissions import ROLE_VIEWER
from tests.test_batch3 import _sale
from tests.test_phase5b_forms import _adj_env, _adj_post, _cash_env, _invoice_env
from tests.test_phase5c_lists import _receipt
from tests.test_print_views import _posted_cheque
from tests.test_ui1_ci_fixes import _login


def _viewer_on(biz, viewer_user, *, warehouses=None):
    """Give the viewer a membership on this business (optionally restricted
    to the given warehouse ids)."""
    from apps.core.models import BusinessMembership, Role

    membership, _ = BusinessMembership.objects.get_or_create(
        business=biz,
        user=viewer_user,
        defaults={"role": Role.ensure_defaults()[ROLE_VIEWER], "is_active": True},
    )
    if warehouses is not None:
        membership.allowed_warehouse_ids = list(warehouses)
        membership.save(update_fields=["allowed_warehouse_ids"])
    return membership


# ------------------------------------------------------------------ Major 1


@pytest.mark.django_db
def test_cheques_page_has_one_live_search_form_and_oob_chip_links(client, manager_user):
    """Only the form carrying the search input may fire live requests; the
    state-chips form stays a plain form. Both chip rows refresh out-of-band
    so a live response also refreshes the chip links (built with the
    current q)."""
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:cheque_list")).content.decode()
    assert len(re.findall(r"<form[^>]*hx-get", html)) == 1
    assert 'id="hesabb-filter-links-kind" hx-swap-oob="true"' in html
    assert 'id="hesabb-filter-links-state" hx-swap-oob="true"' in html


# ------------------------------------------------------------------ Major 4


@pytest.mark.django_db
def test_tx_print_shows_status_and_strikes_reversed_amount(client, manager_user):
    biz, _customer, _service, cash, _bank = _cash_env(manager_user)
    tx = _receipt(biz, _customer, cash, manager_user, 1_000_000)
    _login(client, manager_user, biz)
    posted = client.get(reverse("treasury:tx_print", args=[tx.id])).content.decode()
    assert "قطعی" in posted
    assert "line-through" not in posted
    resp = client.post(
        reverse("treasury:tx_reverse", args=[tx.id]),
        {"effective_date_jalali": "1405/09/12", "reason": "اشتباه"},
    )
    assert resp.status_code == 302
    tx.refresh_from_db()
    assert tx.status == "reversed"
    html = client.get(reverse("treasury:tx_print", args=[tx.id])).content.decode()
    assert "معکوس‌شده" in html
    assert "line-through" in html


@pytest.mark.django_db
def test_tx_print_shows_free_cash_direction(client, manager_user):
    from apps.core.types import jalali_to_gregorian
    from apps.treasury.models import CashTransaction
    from apps.treasury.services import post_cash_transaction

    biz, _customer, _service, _cash, bank = _cash_env(manager_user)
    tx = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_FREE_CASH_ENTRY,
        effective_date=jalali_to_gregorian("1405/09/12"),
        amount_rial=1_000_000,
        free_direction=CashTransaction.FREE_IN,
        financial_account=bank,
        contra_account="2105",
        actor=manager_user,
    )
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:tx_print", args=[tx.id])).content.decode()
    assert "ورود وجه (دریافت)" in html


# ------------------------------------------------------------------ Major 5


@pytest.mark.django_db
def test_kardex_print_hides_cost_columns_without_profit_permission(client, manager_user, viewer_user):
    from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
    from apps.core.types import jalali_to_gregorian

    biz, _customer, items = _invoice_env(manager_user)
    goods = items[0]
    # A purchase first: a sale of an unstocked item is rejected, and the
    # inbound movement is what carries a cost to display.
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ کاردکس", is_vendor=True, actor=manager_user)
    post_invoice(
        business=biz, invoice_type="purchase", effective_date=jalali_to_gregorian("1405/09/01"), party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=100_000)], actor=manager_user,
    )
    _viewer_on(biz, viewer_user)
    _login(client, viewer_user, biz)
    html = client.get(reverse("inventory:kardex_print", args=[goods.id])).content.decode()
    assert '<th class="border border-[#94A3B8] p-2">مبلغ</th>' not in html
    assert "ارزش پس از حرکت" not in html
    _login(client, manager_user, biz)
    html = client.get(reverse("inventory:kardex_print", args=[goods.id])).content.decode()
    assert '<th class="border border-[#94A3B8] p-2">مبلغ</th>' in html
    assert "ارزش پس از حرکت" in html


@pytest.mark.django_db
def test_kardex_print_empty_colspan_follows_permission(client, manager_user, viewer_user):
    biz, _customer, items = _invoice_env(manager_user)
    fresh = items[1]  # never moved: the empty state renders
    _viewer_on(biz, viewer_user)
    _login(client, viewer_user, biz)
    html = client.get(reverse("inventory:kardex_print", args=[fresh.id])).content.decode()
    assert 'colspan="6"' in html
    _login(client, manager_user, biz)
    html = client.get(reverse("inventory:kardex_print", args=[fresh.id])).content.decode()
    assert 'colspan="8"' in html


# ------------------------------------------------------------------ Major 6


@pytest.mark.django_db
def test_kardex_print_enforces_warehouse_restriction(client, manager_user, viewer_user):
    from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
    from apps.core.types import jalali_to_gregorian
    from apps.inventory.models import Warehouse

    biz, _customer, items = _invoice_env(manager_user)
    goods = items[0]
    vendor = create_party(business=biz, name="تأمین‌کنندهٔ کاردکس", is_vendor=True, actor=manager_user)
    post_invoice(
        business=biz, invoice_type="purchase", effective_date=jalali_to_gregorian("1405/09/01"), party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=100_000)], actor=manager_user,
    )
    default_wh = Warehouse.objects.get(business=biz, is_default=True)
    other_wh = Warehouse.objects.create(business=biz, name="انبار دوم")
    _viewer_on(biz, viewer_user, warehouses=[other_wh.id])
    _login(client, viewer_user, biz)
    # Explicitly requesting the restricted warehouse is forbidden.
    resp = client.get(reverse("inventory:kardex_print", args=[goods.id]) + f"?wh={default_wh.id}")
    assert resp.status_code == 403
    # Without ?wh= the report falls back to an allowed warehouse and shows
    # none of the restricted warehouse's movements.
    html = client.get(reverse("inventory:kardex_print", args=[goods.id])).content.decode()
    assert "گردش انباری ثبت نشده است." in html
    # A manager is unaffected.
    _login(client, manager_user, biz)
    resp = client.get(reverse("inventory:kardex_print", args=[goods.id]) + f"?wh={default_wh.id}")
    assert resp.status_code == 200


# ------------------------------------------------------------------ Major 7


@pytest.mark.django_db
def test_report_party_search_works_for_viewer_and_includes_inactive(client, manager_user, viewer_user):
    from apps.commerce.services import create_party

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    inactive = create_party(business=biz, name="مشتری غیرفعال تست", actor=manager_user)
    inactive.is_active = False
    inactive.save(update_fields=["is_active"])
    _viewer_on(biz, viewer_user)
    _login(client, viewer_user, biz)
    resp = client.get(reverse("reporting:report_party_search"), {"q": "غیرفعال"})
    assert resp.status_code == 200
    assert "مشتری غیرفعال تست" in [r["name"] for r in resp.json()["results"]]
    # The old document-entry endpoint stays post_document-only.
    resp = client.get(reverse("commerce:party_search"), {"q": "غیرفعال"})
    assert resp.status_code == 403


# ------------------------------------------------- global search: 1 digit + has_more


@pytest.mark.django_db
def test_global_search_one_digit_invoice_and_has_more(client, manager_user):
    from apps.commerce.services import create_party

    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    _sale(biz, customer, service, manager_user, "1405/09/12", 5_000_000)
    for i in range(1, 7):
        create_party(business=biz, name=f"مشتری جستجو {i}", is_customer=True, actor=manager_user)
    _login(client, manager_user, biz)
    # One digit: invoice group only (the old header search found invoice «1»).
    data = client.get(reverse("reporting:global_search"), {"q": "1"}).json()
    assert [g["key"] for g in data["groups"]] == ["invoices"]
    # One non-digit character: nothing.
    data = client.get(reverse("reporting:global_search"), {"q": "x"}).json()
    assert data["groups"] == [] and data["total"] == 0
    # A Persian digit works too.
    data = client.get(reverse("reporting:global_search"), {"q": "۱"}).json()
    assert [g["key"] for g in data["groups"]] == ["invoices"]
    # has_more follows the 5 shown, not the picker's cap of 20.
    data = client.get(reverse("reporting:global_search"), {"q": "جستجو"}).json()
    parties = next(g for g in data["groups"] if g["key"] == "parties")
    assert parties["total"] == 6
    assert parties["has_more"] is True
    assert len(parties["items"]) == 5


# ------------------------------------------------------------- account picker


@pytest.mark.django_db
def test_account_search_returns_detail_accounts_only_including_inactive(client, manager_user):
    from apps.ledger.models import Account
    from apps.ledger.services import create_subsidiary_account

    biz, _customer, _items = _invoice_env(manager_user)
    _login(client, manager_user, biz)
    rows = client.get(reverse("reporting:account_search"), {"q": ""}).json()["results"]
    codes = {r["code"] for r in rows}
    assert "1" not in codes and "11" not in codes
    assert "1101" in codes
    # Seeded accounts are all system accounts and cannot be deactivated, so
    # the inactive case uses a user-created detail account.
    acc = create_subsidiary_account(
        business=biz, parent_code="11", code="1199", name="حساب معین تست",
        normal_balance=Account.BALANCE_DEBIT, actor=manager_user,
    )
    acc.is_active = False
    acc.save(update_fields=["is_active"])
    rows = client.get(reverse("reporting:account_search"), {"q": "1199"}).json()["results"]
    assert [r["code"] for r in rows] == ["1199"]


# ------------------------------------------------------- accounts list: CWE-203


@pytest.mark.django_db
def test_accounts_list_number_search_respects_masked_visibility(client, manager_user, viewer_user):
    from apps.treasury.models import FinancialAccount
    from apps.treasury.services import create_financial_account

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    create_financial_account(
        business=biz,
        account_type=FinancialAccount.TYPE_BANK,
        name="بانک تست",
        account_number="1234567890",
        actor=manager_user,
    )
    _viewer_on(biz, viewer_user)
    _login(client, viewer_user, biz)
    base = reverse("treasury:account_list")
    # A 6-digit query would probe beyond the visible last 4 digits.
    html = client.get(base, {"q": "123456"}).content.decode()
    assert "بانک تست" not in html
    # The visible suffix (and its Persian form) still finds the account.
    html = client.get(base, {"q": "7890"}).content.decode()
    assert "بانک تست" in html
    html = client.get(base, {"q": "۷۸۹۰"}).content.decode()
    assert "بانک تست" in html
    # With the permission, the full number is searchable.
    _login(client, manager_user, biz)
    html = client.get(base, {"q": "123456"}).content.decode()
    assert "بانک تست" in html


@pytest.mark.django_db
def test_account_number_saved_in_ascii_digits(client, manager_user):
    from apps.treasury.models import FinancialAccount

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.post(
        reverse("treasury:account_list"),
        {
            "action": "create",
            "account_type": "bank",
            "name": "بانک ارقام",
            "account_number": "۶۱۰۴۳۲۱",
            "negative_balance_policy": "block",
        },
    )
    assert resp.status_code == 302
    acc = FinancialAccount.objects.get(business=biz, name="بانک ارقام")
    assert acc.account_number == "6104321"


@pytest.mark.django_db
def test_accounts_list_live_search_keeps_selected_type(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("treasury:account_list"), {"type": "bank"}).content.decode()
    assert '<input type="hidden" name="type" value="bank">' in html


# ------------------------------------------------------------- print / chrome


@pytest.mark.django_db
def test_htmx_history_cache_disabled(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode()
    assert '"historyCacheSize": 0' in html
    assert '"refreshOnHistoryMiss": true' in html
    assert '"timeout": 30000' in html


@pytest.mark.django_db
def test_dashboard_print_button_after_kpi_grid(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode()
    assert "grid grid-cols-2 lg:grid-cols-4" in html  # KPI grid present
    assert html.index("data-hesabb-print") > html.index("grid grid-cols-2 lg:grid-cols-4")


@pytest.mark.django_db
def test_print_button_shows_non_tax_label(client, manager_user):
    biz, *_ = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode()
    assert "صورتحساب داخلی — غیرمالیاتی" in html


@pytest.mark.django_db
def test_party_adjustment_detail_prints_with_non_tax_label(client, manager_user):
    from apps.treasury.models import PartyAdjustment

    biz, customer, contra = _adj_env(manager_user)
    _login(client, manager_user, biz)
    resp = _adj_post(client, customer, contra, "post")
    assert resp.status_code == 302
    adj = PartyAdjustment.objects.get(business=biz)
    html = client.get(reverse("treasury:party_adjustment_detail", args=[adj.id])).content.decode()
    assert "صورتحساب داخلی — غیرمالیاتی" in html


@pytest.mark.django_db
def test_cheque_print_marks_cancelled_events(client, manager_user):
    from apps.core.types import jalali_to_gregorian
    from apps.treasury.cheques import undo_last_cheque_event
    from apps.treasury.models import Cheque

    _biz, _customer, cheque = _posted_cheque(client, manager_user)
    cheque = Cheque.objects.get(pk=cheque.id)
    undo_last_cheque_event(
        cheque=cheque,
        effective_date=jalali_to_gregorian("1405/09/12"),
        reason="اشتباه",
        actor=manager_user,
    )
    html = client.get(reverse("treasury:cheque_print", args=[cheque.id])).content.decode()
    assert "حذف شد در" in html
    assert "line-through" in html


# ------------------------------------------------------------- JS source pins


def _js() -> str:
    return (Path(settings.BASE_DIR) / "static" / "js" / "hesabb_forms.js").read_text(encoding="utf-8")


def test_js_remaining_results_no_longer_collides_with_discount_toggle():
    js = _js()
    assert "remainingResults" in js
    assert "state.more = Math.max" not in js
    assert "this.more = Math.max" not in js
    # blankRow keeps exactly one `more` key — the discount toggle.
    blank = next(line for line in js.splitlines() if line.strip().startswith("function blankRow()"))
    assert blank.count("more:") == 1
    assert "more: false" in blank
    assert "remainingResults: 0" in blank


def test_js_global_search_invalidates_before_short_query_return():
    js = _js()
    start = js.index("hesabbGlobalSearch")
    seq = js.index("var mine = ++this.seq;", start)
    short = js.index("if (query.length < 2", start)
    assert seq < short  # in-flight responses are invalidated first
    assert r"/^\d$/.test(ascii(query))" in js  # one digit = invoice number


def test_js_quick_create_applies_only_when_intent_unchanged():
    js = _js()
    assert "this.party.q.trim() === name && !this.party.id" in js
    assert "this.txType === txType" in js
    assert "this.newParty.open && (this.newParty.name || '').trim() === name" in js
    assert "(row.q || '').trim() === name && !row.item" in js


def test_js_filter_picker_keeps_label_apart_from_query():
    js = _js()
    assert "this.value && this.q === this.label" in js


def test_js_tx_quick_post_reads_csrf_token_from_the_document():
    """Probe finding: the tx-form quick-create POST 403'd in a real browser.

    quickPost read the CSRF token via this.$el, but Alpine's $el is the
    element the invoking directive sits on (the quick-add button), not the
    <form> — so the lookup returned null, the X-CSRFToken header went out
    empty, and Django rejected every quick-create from the four tx forms
    (receipt/payment, cheque, multi-pay, party adjustment). The token must
    come from the document instead; the invoice form keeps its own
    $refs.form path, which is call-site independent.
    """
    js = _js()
    assert "this.$el.querySelector('[name=csrfmiddlewaretoken]')" not in js
    assert "this.$el && this.$el.querySelector" not in js
    # The tx quickPost is the second `async quickPost` in the file.
    first = js.index("async quickPost")
    tx = js.index("async quickPost", first + 1)
    body = js[tx:tx + 1200]
    assert "document.querySelector('input[name=csrfmiddlewaretoken]')" in body
    # The invoice-form quickPost still uses its $refs.form path.
    assert "this.$refs.form.querySelector('[name=csrfmiddlewaretoken]')" in js


def test_quick_add_buttons_have_keyboard_activation():
    base = Path(settings.BASE_DIR) / "templates"
    for rel in (
        "treasury/tx_form.html",
        "treasury/cheque_form.html",
        "treasury/multi_pay_form.html",
        "treasury/party_adjustment_form.html",
    ):
        text = (base / rel).read_text(encoding="utf-8")
        assert '@mousedown.prevent="quickParty()" @click="quickParty()"' in text
    invoice = (base / "commerce/invoice_form.html").read_text(encoding="utf-8")
    assert '@mousedown.prevent="quickParty()" @click="quickParty()"' in invoice
    assert '@mousedown.prevent="quickItem(row)" @click="quickItem(row)"' in invoice

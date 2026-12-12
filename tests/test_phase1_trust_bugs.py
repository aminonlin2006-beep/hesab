"""Phase 1 trust bugs (UI debug/rewrite report): B-01, B-02, B-03.

B-01 invoice line totals recalculated only after blur/debounce/server
round-trip. B-02 party/item combobox filtering intermittently did not
trigger on typed text. B-03 search did not normalise ZWNJ (or Arabic
letter/digit variants), so «تأمینکننده» found nothing.
"""

from __future__ import annotations

import pathlib

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _invoice_env
from tests.test_ui1_ci_fixes import _login

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_normalize_search_text_folds_zwnj_arabic_and_digits():
    from apps.core.types import normalize_search_text

    assert normalize_search_text("تأمین‌کننده") == normalize_search_text("تأمينكننده")
    assert normalize_search_text("تأمین کننده") == normalize_search_text("تأمین‌کننده")
    assert normalize_search_text("کالای ۱۲۳") == normalize_search_text("كالاي 123")
    assert normalize_search_text("UI-TEST-۰۰۱") == "ui-test-001"


@pytest.mark.django_db
@pytest.mark.parametrize("query", ["تأمینکننده", "تامين كننده", "تأمین‌کننده تست"])
def test_party_search_ignores_zwnj_and_arabic_variants(client, manager_user, query):
    from apps.commerce.services import create_party

    biz, _customer, _items = _invoice_env(manager_user)
    create_party(business=biz, name="تأمین‌کننده تست رابط کاربری", is_vendor=True, actor=manager_user)
    _login(client, manager_user, biz)
    data = client.get(reverse("commerce:party_search"), {"q": query, "role": "vendor"}).json()
    assert [r["name"] for r in data["results"]] == ["تأمین‌کننده تست رابط کاربری"]


@pytest.mark.django_db
def test_item_search_ignores_zwnj_and_digit_variants(client, manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, _customer, _items = _invoice_env(manager_user)
    create_item(
        business=biz,
        item_type=Item.TYPE_GOODS,
        code="UI-TEST-001",
        name="کالای تست رابط‌کاربری ۱۲۳",
        actor=manager_user,
    )
    _login(client, manager_user, biz)
    for query in ["رابطكاربري", "رابط کاربری 123", "UI-TEST-۰۰۱"]:
        data = client.get(reverse("commerce:item_search"), {"q": query, "type": "sales"}).json()
        assert any(r["name"].startswith("کالای تست") for r in data["results"]), query


def test_invoice_line_total_is_live_on_input():
    js = (ROOT / "static/js/hesabb_forms.js").read_text(encoding="utf-8")
    html = (ROOT / "templates/commerce/invoice_form.html").read_text(encoding="utf-8")
    # B-01: local row net on every keystroke, shown before server preview.
    assert "rowNet(row)" in js and "rowNet(row)" in html
    assert '@input.debounce.150ms="refresh()"' in html


def test_combobox_search_sequence_is_per_combobox():
    js = (ROOT / "static/js/hesabb_forms.js").read_text(encoding="utf-8")
    # B-02: party and item searches must not share one sequence counter.
    assert "state._seq" in js
    lookup = js.split("async lookup(url, state, extra)")[1].split("move(state, delta)")[0]
    assert "this.searchSeq" not in lookup

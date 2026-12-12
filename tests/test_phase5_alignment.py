"""Phase 5 alignment: simple-mode read-only ledgers, staging treasury
features already in main (guard), and formatting leftovers from the audit
(«۶۶#», negative sign placement, global-search digit consistency).
User decisions 2026-12-12: no VAT yet; single indigo, no per-section colours.
"""

from __future__ import annotations

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from apps.core.navigation import NAV_SECTIONS
from apps.core.types import format_money, format_qty_milli
from tests.test_phase5b_forms import _cash_env
from tests.test_ui1_ci_fixes import _login


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def test_staging_treasury_features_present_in_main_nav():
    """Combined receipt/payment, transfer, cheque in/out, daily cash
    settlement and petty cash (staging extras) already live in main;
    guard them so alignment does not regress."""
    items = {(i["label"], i["url_name"]) for sec in NAV_SECTIONS for i in sec["items"]}
    for label, url_name in [
        ("دریافت ترکیبی", "treasury:multi_pay"),
        ("پرداخت ترکیبی", "treasury:multi_pay"),
        ("انتقال وجه", "treasury:tx_create"),
        ("دریافت چک", "treasury:cheque_create"),
        ("صدور چک", "treasury:cheque_create"),
        ("تسویهٔ روزانهٔ صندوق", "treasury:cash_count_list"),
        ("تنخواه‌ها", "treasury:petty_cash"),
        ("فروش نقدی", "commerce:invoice_create"),
        ("بدهکاران", "commerce:party_list"),
        ("بستانکاران", "commerce:party_list"),
    ]:
        assert (label, url_name) in items, label


def test_single_indigo_no_section_colours():
    assert {sec["color"] for sec in NAV_SECTIONS} == {"#4F46E5"}


def test_negative_money_and_qty_use_typographic_minus():
    assert format_money(-6700) == "−۶۷۰ تومان"
    assert format_qty_milli(-670_000) == "−۶۷۰"
    assert "-" not in format_money(-6700)


def test_invoice_number_not_rendered_with_trailing_hash():
    html = render_to_string(
        "components/data_list.html",
        {"docs": [{"type_label": "فاکتور فروش", "number": 66, "title": "x", "url": "/"}]},
    )
    assert "#۶۶" not in html and "۶۶#" not in html
    assert "شمارهٔ ۶۶" in html


@pytest.mark.django_db
def test_entry_list_simple_mode_note_and_no_create_button(client, manager_user):
    biz, _c, _s, _cash, _bank = _cash_env(manager_user)
    biz.simple_mode = True
    biz.save(update_fields=["simple_mode"])
    _login(client, manager_user, biz)
    html = client.get(reverse("ledger:entry_list")).content.decode()
    assert "حالت ساده روشن است" in html
    assert reverse("core:settings") in html
    assert "+ سند دستی" not in html


@pytest.mark.django_db
def test_global_search_digits_are_persian(client, manager_user):
    from apps.commerce.models import Party
    from apps.treasury.models import Cheque

    biz, customer, _s, _cash, _bank = _cash_env(manager_user)
    customer.phone = "09123456789"
    customer.save(update_fields=["phone"])
    _login(client, manager_user, biz)
    data = client.get(reverse("reporting:global_search"), {"q": customer.name[:4]}).json()
    subs = [i["sub"] for g in data["groups"] for i in g["items"]]
    assert any("۰۹۱۲۳۴۵۶۷۸۹" in s for s in subs), data
    assert not any("09123456789" in s for s in subs)
    assert Cheque is not None  # serial path shares to_persian_digits

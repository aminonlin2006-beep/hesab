"""Review 2026-12-13: regression tests for the UI/keyboard fixes of that review."""

from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _invoice_env, _preview


@pytest.mark.django_db
def test_party_list_shows_no_customer_vendor_role(client, manager_user):
    from apps.commerce.services import create_party

    biz, customer, _items = _invoice_env(manager_user)
    create_party(business=biz, name="شخص دوطرفه", is_customer=True, is_vendor=True, phone="09120000000", actor=manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:party_list")).content.decode()
    assert "شخص دوطرفه" in html
    assert "مشتری و تأمین‌کننده" not in html
    assert "تأمین‌کننده ·" not in html


@pytest.mark.django_db
def test_receipt_and_payment_titles_have_no_role(client, manager_user):
    from apps.treasury.models import CashTransaction

    labels = dict(CashTransaction.TX_TYPE_CHOICES) if hasattr(CashTransaction, "TX_TYPE_CHOICES") else dict(
        CashTransaction._meta.get_field("tx_type").choices
    )
    assert labels["receipt"] == "دریافت"
    assert labels["payment"] == "پرداخت"


@pytest.mark.django_db
def test_cash_sale_title_and_single_cash_box_preselected(client, manager_user):
    from apps.treasury.models import FinancialAccount
    from apps.treasury.services import create_financial_account

    biz, _customer, _items = _invoice_env(manager_user)
    FinancialAccount.objects.filter(business=biz, account_type=FinancialAccount.TYPE_CASH).update(is_active=False)
    cash = create_financial_account(business=biz, account_type=FinancialAccount.TYPE_CASH, name="تنها صندوق", actor=manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_create"), {"type": "sales", "mode": "cash"}).content.decode()
    assert "<title>فروش نقدی" in html
    assert f"cashOnly: '{cash.id}'" in html


@pytest.mark.django_db
def test_live_preview_reports_missing_stock_before_review(client, manager_user):
    _biz, customer, items = _invoice_env(manager_user)
    client.force_login(manager_user)
    data = _preview(client, customer, items[:1], prices=["۱۰٬۰۰۰"], qtys=["5"]).json()
    assert any("کافی نیست" in e for e in data["errors"]), data


@pytest.mark.django_db
def test_manager_sees_todays_work_and_work_section_after_people(manager_user):
    from apps.core.models import BusinessMembership
    from apps.core.navigation import assembled_sections, build_navigation_context

    biz = BusinessMembership.objects.get(user=manager_user).business
    biz.work_management_enabled = True
    biz.save(update_fields=["work_management_enabled"])
    ids = [s["id"] for s in assembled_sections(biz)]
    assert ids.index("work_management") == ids.index("people") + 1
    nav = build_navigation_context({"manage_settings", "view_reports"}, business=biz)
    work = next(s for s in nav["nav_sections"] if s["id"] == "work_management")
    assert any(i["label"] == "کارهای امروز" for i in work["items"])


@pytest.mark.django_db
def test_module_sections_have_their_own_icons(manager_user):
    from apps.core.models import BusinessMembership
    from apps.core.navigation import assembled_sections

    biz = BusinessMembership.objects.get(user=manager_user).business
    for field in ("payroll_enabled", "production_enabled", "work_management_enabled", "ai_assistant_enabled"):
        setattr(biz, field, True)
    biz.save()
    icons = {s["id"]: s["icon"] for s in assembled_sections(biz)}
    assert icons["payroll"] == "wallet"
    assert icons["production"] == "factory"
    assert icons["work_management"] == "clipboard"
    assert icons["ai_assistant"] == "sparkle"


@pytest.mark.django_db
def test_invoice_form_keyboard_hooks_present(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode()
    assert 'enterParty()' in html and 'enterItem(row)' in html
    assert '@keydown.enter="blockEnter"' in html
    assert 'submitReview()' in html
    assert 'tabindex="-1" @click="step(row, -1)"' in html


@pytest.mark.django_db
def test_journal_form_enter_defaults_to_review(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("ledger:entry_create")).content.decode()
    form_start = html.index('hesabbJournalForm()')
    first_submit = html.index('type="submit"', form_start)
    assert 'value="review"' in html[first_submit:first_submit + 80]


@pytest.mark.django_db
def test_desktop_tiles_show_four_options_and_a_more_button(client, manager_user):
    _invoice_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("core:dashboard")).content.decode()
    start = html.index('id="section-sales"')
    tile = html[start:html.index('id="section-', start + 10)]
    assert tile.count('x-show="all"') >= 1
    assert "همه (" in tile

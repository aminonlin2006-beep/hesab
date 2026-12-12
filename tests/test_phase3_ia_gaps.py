"""Phase 3: IA & gaps (B-05/B-06/B-10/B-11/B-12/B-21/B-22)."""

from __future__ import annotations

import pytest
from django.core import mail
from django.urls import reverse

from apps.core.navigation import NAV_SECTIONS
from apps.core.types import jalali_to_gregorian
from apps.treasury.models import CashTransaction
from tests.test_phase5b_forms import _cash_env
from tests.test_ui1_ci_fixes import _login


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def test_nav_has_no_duplicate_entries():
    seen = []
    for sec in NAV_SECTIONS:
        for item in sec["items"]:
            seen.append((item["url_name"], item.get("query", "")))
    assert len(seen) == len(set(seen)), [s for s in seen if seen.count(s) > 1]


@pytest.mark.django_db
def test_other_income_posts_to_4201(client, manager_user):
    from apps.treasury.services import post_cash_transaction

    biz, _customer, _service, cash, _bank = _cash_env(manager_user)
    tx = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_OTHER_INCOME,
        effective_date=jalali_to_gregorian("1405/09/12"),
        amount_rial=5_000_000,
        financial_account=cash,
        description="سود بانکی",
        actor=manager_user,
    )
    assert tx.status == CashTransaction.STATUS_POSTED
    assert tx.contra_account.code == "4201"
    lines = {ln.account.code: (ln.debit, ln.credit) for ln in tx.journal_entry.lines.all()}
    assert lines["1101"] == (5_000_000, 0)
    assert lines["4201"] == (0, 5_000_000)


@pytest.mark.django_db
def test_other_income_form_open_in_simple_mode(client, manager_user):
    biz, _c, _s, _cash, _bank = _cash_env(manager_user)
    biz.simple_mode = True
    biz.save(update_fields=["simple_mode"])
    _login(client, manager_user, biz)
    resp = client.get(reverse("treasury:tx_create"), {"tx_type": "other_income"})
    assert resp.status_code == 200
    assert "درآمد متفرقه" in resp.content.decode()


@pytest.mark.django_db
def test_create_business_from_ui(client, manager_user):
    from apps.core.models import Business, BusinessMembership
    from apps.ledger.models import Account, FiscalYear
    from apps.treasury.models import FinancialAccount

    client.force_login(manager_user)
    resp = client.post(reverse("core:business_select"), {"action": "create", "name": "فروشگاه تازه"})
    assert resp.status_code == 302
    biz = Business.objects.get(name="فروشگاه تازه")
    assert biz.simple_mode and biz.auto_settle
    assert BusinessMembership.objects.filter(business=biz, user=manager_user, is_active=True).exists()
    assert Account.objects.filter(business=biz, code="4201").exists()
    assert FiscalYear.objects.filter(business=biz, status=FiscalYear.STATUS_OPEN).exists()
    assert FinancialAccount.objects.filter(business=biz, account_type=FinancialAccount.TYPE_CASH).exists()
    assert client.session["active_business_id"] == biz.id


@pytest.mark.django_db
def test_password_reset_flow(client, manager_user):
    manager_user.email = "mgr@example.com"
    manager_user.save(update_fields=["email"])
    resp = client.post(reverse("core:password_reset"), {"email": "mgr@example.com"})
    assert resp.status_code == 302
    assert len(mail.outbox) == 1
    assert "/reset/" in mail.outbox[0].body
    # Unknown email: same redirect, no mail (no account enumeration).
    resp = client.post(reverse("core:password_reset"), {"email": "nobody@example.com"})
    assert resp.status_code == 302
    assert len(mail.outbox) == 1
    login_page = client.get(reverse("core:login")).content.decode()
    assert "فراموش" in login_page


@pytest.mark.django_db
def test_duplicate_phone_warns_but_allows(client, manager_user):
    biz, _c, _s, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    url = reverse("commerce:party_list")
    client.post(url, {"action": "create", "name": "شخص یک", "phone": "09121111111"})
    resp = client.post(url, {"action": "create", "name": "شخص دو", "phone": "۰۹۱۲۱۱۱۱۱۱۱"}, follow=True)
    body = resp.content.decode()
    assert "شخص دو" in body
    assert "یکی است" in body  # duplicate-phone warning shown


@pytest.mark.django_db
def test_item_purchase_price_and_opening_stock(client, manager_user):
    from apps.inventory.models import Item, StockBalance

    biz, _c, _s, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.post(
        reverse("inventory:item_list"),
        {
            "action": "create", "item_type": "goods", "code": "OPEN-1", "name": "کالای اول دوره",
            "base_unit": "عدد", "default_sale_price": "۲۰۰۰۰", "default_purchase_price": "۱۰۰۰۰",
            "opening_qty": "۵", "is_integer_only": "on",
        },
    )
    assert resp.status_code == 302
    item = Item.objects.get(business=biz, code="OPEN-1")
    assert item.default_purchase_price == 100_000  # 10,000 Toman in Rials
    bal = StockBalance.objects.get(business=biz, item=item)
    assert bal.qty_milli == 5_000
    assert bal.value_rial == 500_000


@pytest.mark.django_db
def test_cash_box_visible_in_account_list(client, manager_user):
    """B-10: a cash box offered in transaction selects also appears in the list."""
    biz, _c, _s, cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    body = client.get(reverse("treasury:account_list")).content.decode()
    assert cash.name in body

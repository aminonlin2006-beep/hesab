"""Phase 1 UI redesign: dashboard-alert dismissals (design §4).

Covers the endpoint validation, the signature rule, per-row isolation,
per-user isolation and lazy pruning — all through the service layer for
seeding plus the Django test client for the endpoint and the dashboard.
"""
import json

import jdatetime
import pytest
from django.urls import reverse

from apps.commerce.models import Invoice
from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
from apps.core.models import DashboardAlertDismissal, Reminder
from apps.core.types import jalali_to_gregorian, today_tehran
from apps.inventory.models import Item
from apps.inventory.services import (
    create_item,
    ensure_default_warehouse,
    update_item_negative_policy,
)
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.services import dashboard_kpis
from apps.treasury.models import CashTransaction, FinancialAccount
from apps.treasury.services import create_financial_account, post_cash_transaction
from tests.test_ui1_ci_fixes import _login

DISMISS_URL = reverse("core:dashboard_alert_dismiss")


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    """Dashboard GETs render {% static %}; the clone has no collected
    manifest, so use plain storage (same override as the Playwright probe)."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def dismiss_env(db, business, manager_user, accountant_user):
    seed_default_coa(business, manager_user)
    # The fixture dates come from today_tehran(): derive the fiscal year
    # from today, or every test in this file breaks at fixture setup once
    # the run date leaves 1405 (CodeRabbit review 1 on PR #5, Major).
    today = today_tehran()
    jy = jdatetime.date.fromgregorian(day=today.day, month=today.month, year=today.year).year
    fy = create_fiscal_year(
        business=business,
        name=f"سال مالی {jy}",
        start_date=jalali_to_gregorian(f"{jy}/01/01"),
        end_date=jalali_to_gregorian(f"{jy}/12/29"),
        actor=manager_user,
    )
    ensure_default_warehouse(business)
    cash_acc = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق اصلی",
        negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING,
        actor=accountant_user,
    )
    create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_BANK,
        name="بانک سامان",
        account_number="1234567890",
        actor=accountant_user,
    )
    customer = create_party(
        business=business, name="مشتری نمونه", is_customer=True, is_vendor=False, actor=accountant_user
    )
    vendor = create_party(
        business=business, name="فروشنده نمونه", is_customer=False, is_vendor=True, actor=accountant_user
    )
    item = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="ITM-100",
        name="کالای اصلی",
        default_sale_price=200_000,
        actor=accountant_user,
    )
    # Low-stock row: reorder point 5 units, stock 0 (create_item has no
    # reorder-point parameter).
    item.reorder_point_milli = 5_000
    item.save(update_fields=["reorder_point_milli"])
    update_item_negative_policy(
        item=item, negative_stock_policy=Item.NEG_ALLOW, reason="تست بستن هشدار", actor=manager_user
    )
    # Negative cash: pay 100,000 out of an empty cash box (allowed with warning).
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=today_tehran(),
        amount_rial=100_000,
        financial_account=cash_acc,
        party=vendor,
        actor=accountant_user,
        confirm_warnings=True,
    )
    # Negative stock + provisional cost: sell 2 units with no stock and no cost history.
    sale = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=today_tehran(),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=2_000, unit_price_rial=150_000)],
        actor=accountant_user,
        confirm_warnings=True,
    )
    # Due reminder on the still-open sales invoice.
    reminder = Reminder.objects.create(
        business=business,
        doc_type="invoice",
        doc_id=sale.id,
        due_date=today_tehran(),
        days_before=0,
        note="",
        is_active=True,
        created_by=manager_user,
    )
    kpis = dashboard_kpis(fiscal_year=fy)
    assert kpis["any_negative_cash"] is True
    assert kpis["negative_stock_count"] > 0
    assert kpis["provisional_lines_count"] > 0
    assert kpis["negative_cash_account_ids"] == [cash_acc.id]
    return {
        "business": business,
        "fy": fy,
        "cash_acc": cash_acc,
        "customer": customer,
        "vendor": vendor,
        "item": item,
        "sale": sale,
        "reminder": reminder,
        "kpis": kpis,
    }


def _post_dismiss(client, **payload):
    return client.post(
        DISMISS_URL,
        data=json.dumps(payload),
        content_type="application/json",
    )


def _dashboard(client):
    return client.get(reverse("core:dashboard"))


@pytest.mark.django_db
def test_dismiss_negative_cash_hides_until_condition_changes(
    client, manager_user, accountant_user, dismiss_env
):
    biz = dismiss_env["business"]
    _login(client, manager_user, biz)
    sig = ",".join(str(i) for i in dismiss_env["kpis"]["negative_cash_account_ids"])

    resp = _post_dismiss(client, alert_type="negative_cash", signature=sig)
    assert resp.status_code == 200, resp.content.decode()
    assert resp.json() == {"ok": True}
    assert DashboardAlertDismissal.objects.filter(
        business=biz, user=manager_user, alert_type="negative_cash", entity_key__isnull=True
    ).exists()

    # The alert is gone from the dashboard for this user…
    page = _dashboard(client)
    assert "هشدار ماندهٔ منفی وجه" not in page.content.decode()
    # …but still visible for another user (per-user dismissal, §4.7).
    from django.test import Client as DjClient

    other = DjClient()
    _login(other, accountant_user, biz)
    assert "هشدار ماندهٔ منفی وجه" in other.get(reverse("core:dashboard")).content.decode()


@pytest.mark.django_db
def test_dismiss_accepts_form_data(client, manager_user, dismiss_env):
    """The browser posts FormData, not JSON: multipart parsing must work
    (RawPostDataException + QueryDict-unpacks-to-lists both bit here)."""
    biz = dismiss_env["business"]
    _login(client, manager_user, biz)
    sig = ",".join(str(i) for i in dismiss_env["kpis"]["negative_cash_account_ids"])
    resp = client.post(
        DISMISS_URL, data={"alert_type": "negative_cash", "signature": sig}
    )
    assert resp.status_code == 200, resp.content.decode()
    assert resp.json() == {"ok": True}
    assert DashboardAlertDismissal.objects.filter(
        business=biz, user=manager_user, alert_type="negative_cash"
    ).exists()


@pytest.mark.django_db
def test_dismiss_rejects_stale_signature(client, manager_user, dismiss_env):
    biz = dismiss_env["business"]
    _login(client, manager_user, biz)
    resp = _post_dismiss(client, alert_type="negative_cash", signature="999999")
    assert resp.status_code == 400
    assert "تغییر کرده" in resp.json()["error"]
    assert not DashboardAlertDismissal.objects.filter(business=biz, user=manager_user).exists()


@pytest.mark.django_db
def test_dismiss_rejects_invisible_alert_and_bad_type(client, manager_user, dismiss_env):
    biz = dismiss_env["business"]
    _login(client, manager_user, biz)
    # opening_not_posted is registered but has no producer yet: never visible.
    resp = _post_dismiss(client, alert_type="opening_not_posted", entity_key="1")
    assert resp.status_code == 400
    resp = _post_dismiss(client, alert_type="no_such_alert")
    assert resp.status_code == 400
    assert not DashboardAlertDismissal.objects.filter(business=biz, user=manager_user).exists()


@pytest.mark.django_db
def test_dismiss_due_reminder_requires_post_document(client, viewer_user, dismiss_env):
    biz = dismiss_env["business"]
    _login(client, viewer_user, biz)
    resp = _post_dismiss(
        client, alert_type="due_reminder", entity_key=str(dismiss_env["reminder"].id)
    )
    assert resp.status_code == 403
    assert not DashboardAlertDismissal.objects.filter(business=biz, user=viewer_user).exists()


@pytest.mark.django_db
def test_dismiss_low_stock_row_is_per_row(client, manager_user, dismiss_env):
    biz = dismiss_env["business"]
    _login(client, manager_user, biz)
    item = dismiss_env["item"]
    resp = _post_dismiss(client, alert_type="low_stock_item", entity_key=str(item.id))
    assert resp.status_code == 200, resp.content.decode()
    page = _dashboard(client).content.decode()
    # This row is gone…
    assert "کالای اصلی" not in page
    # …but the section header stays only if other rows exist; with a single
    # row the whole section disappears (template guard, design §4.3).
    assert "کالای رو به اتمام" not in page
    # …and the other alerts are untouched.
    assert "هشدار ماندهٔ منفی وجه" in page
    assert "هشدار موجودی منفی کالا" in page


@pytest.mark.django_db
def test_dismiss_pruned_when_condition_resolves(client, manager_user, dismiss_env):
    """Lazy prune (§4.4 rule 1): resolve the negative balance → the dismissal
    row is deleted at the next dashboard load, so a future negative balance
    shows the alert again."""
    from apps.treasury.services import post_cash_transaction as _post_cash

    biz = dismiss_env["business"]
    _login(client, manager_user, biz)
    sig = ",".join(str(i) for i in dismiss_env["kpis"]["negative_cash_account_ids"])
    assert _post_dismiss(client, alert_type="negative_cash", signature=sig).status_code == 200
    assert DashboardAlertDismissal.objects.filter(business=biz, user=manager_user).count() == 1

    # Resolve: receive 100,000 back into the cash box.
    _post_cash(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=today_tehran(),
        amount_rial=100_000,
        financial_account=dismiss_env["cash_acc"],
        party=dismiss_env["vendor"],
        actor=manager_user,
    )
    page = _dashboard(client)
    assert "هشدار ماندهٔ منفی وجه" not in page.content.decode()
    # The stale dismissal is gone, so a new negative balance shows again.
    assert DashboardAlertDismissal.objects.filter(business=biz, user=manager_user).count() == 0
    _post_cash(
        business=biz,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=today_tehran(),
        amount_rial=50_000,
        financial_account=dismiss_env["cash_acc"],
        party=dismiss_env["vendor"],
        actor=manager_user,
        confirm_warnings=True,
    )
    assert "هشدار ماندهٔ منفی وجه" in _dashboard(client).content.decode()


def test_signature_rule_unit_level():
    """The signature rule (§4.4) on stub kpis dicts: same culprits → hidden,
    changed culprits → shown again, cleared condition → pruned."""
    from apps.core.dashboard_alerts import build_signature, current_aggregate_signatures

    assert build_signature([31, 12, 12]) == "12,31"
    kpis = {
        "any_negative_cash": True,
        "negative_cash_account_ids": [12, 31],
        "negative_stock_count": 1,
        "negative_stock_balance_ids": [7],
        "provisional_lines_count": 0,
        "provisional_line_ids": [],
    }
    sigs = current_aggregate_signatures(kpis)
    assert sigs["negative_cash"] == "12,31"
    assert sigs["negative_stock"] == "7"
    assert sigs["provisional_cost"] is None

    # A user/business pair is needed only for the DB-backed prune path;
    # the pure signature computation above already pins the rule.
    assert current_aggregate_signatures(None) == {
        "negative_cash": None,
        "negative_stock": None,
        "provisional_cost": None,
    }
    assert current_aggregate_signatures({}) == {
        "negative_cash": None,
        "negative_stock": None,
        "provisional_cost": None,
    }


@pytest.mark.django_db
def test_dismiss_provisional_cost_with_long_signature(client, manager_user, dismiss_env):
    """CodeRabbit review 3 on PR #5 (Stability): with 200 provisional sale
    lines the sorted-id signature is ~693 chars — over the old 512-char
    CharField, so PostgreSQL rejected the insert and dismiss failed with
    500. The signature is a TextField now: the full signature is stored,
    compared whole (never truncated), and the dismissal persists."""
    biz = dismiss_env["business"]
    _login(client, manager_user, biz)
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=today_tehran(),
        party=dismiss_env["customer"],
        lines=[
            InvoiceLineInput(item=dismiss_env["item"], qty_milli=1_000, unit_price_rial=150_000)
            for _ in range(200)
        ],
        actor=manager_user,
        confirm_warnings=True,
    )
    kpis = dashboard_kpis(fiscal_year=dismiss_env["fy"])
    assert kpis["provisional_lines_count"] >= 200
    sig = ",".join(str(i) for i in kpis["provisional_line_ids"])
    assert len(sig) > 512, f"signature is only {len(sig)} chars — the test proves nothing"
    resp = _post_dismiss(client, alert_type="provisional_cost", signature=sig)
    assert resp.status_code == 200, resp.content.decode()
    assert resp.json() == {"ok": True}
    row = DashboardAlertDismissal.objects.get(
        business=biz, user=manager_user, alert_type="provisional_cost"
    )
    assert row.signature == sig
    assert "هشدار بهای موقت" not in _dashboard(client).content.decode()

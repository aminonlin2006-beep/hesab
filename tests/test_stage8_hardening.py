"""Stage 8 PostgreSQL integrity, security, and PWA acceptance tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connections, transaction
from django.urls import reverse

from apps.commerce.models import Party
from apps.core.auth_security import audit_login_failure, login_is_locked
from apps.core.models import AuditEvent, Business, DocumentCounter
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import StockMovement
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine
from apps.ledger.services import JournalLineInput, post_journal_entry, reverse_journal_entry, seed_default_coa
from apps.treasury.models import CashMovement, CashTransaction, FinancialAccount, OpeningBatchLine
from apps.treasury.services import (
    OpeningLineInput,
    create_financial_account,
    post_cash_transaction,
    post_opening_balance,
)


@pytest.fixture
def stage8_ledger(business, manager_user):
    seed_default_coa(business, manager_user)
    fy = FiscalYear.objects.create(
        business=business,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
    )
    return fy, Account.objects.get(business=business, code="1201"), Account.objects.get(business=business, code="4101")


def _post_balanced_entry(business, manager_user, fy, debit, credit, amount=100):
    return post_journal_entry(
        business=business,
        effective_date=fy.start_date,
        description="Stage 8 integrity fixture",
        lines=[JournalLineInput(account=debit, debit=amount), JournalLineInput(account=credit, credit=amount)],
        actor=manager_user,
        fiscal_year=fy,
        is_manual=False,
    )


@pytest.mark.django_db(transaction=True)
def test_postgresql_raw_sql_immutability_triggers(business, manager_user, stage8_ledger):
    fy, cash_gl, revenue = stage8_ledger
    entry = _post_balanced_entry(business, manager_user, fy, cash_gl, revenue)
    event = AuditEvent.objects.create(event_type="stage8_trigger_test")
    warehouse = ensure_default_warehouse(business)
    item = create_item(
        business=business, item_type="goods", code="ST8-TRG", name="کالای ساختگی",
        default_sale_price=10, actor=manager_user,
    )
    cash = create_financial_account(
        business=business, account_type=FinancialAccount.TYPE_CASH,
        name="صندوق trigger", actor=manager_user,
    )
    customer = Party.objects.create(business=business, name="مشتری trigger")
    post_opening_balance(
        business=business,
        effective_date=fy.start_date,
        actor=manager_user,
        lines=[
            OpeningLineInput(line_kind=OpeningBatchLine.KIND_CASH_BANK, amount_rial=1000, financial_account=cash),
            OpeningLineInput(line_kind=OpeningBatchLine.KIND_INVENTORY, amount_rial=100, qty_milli=1000, item=item, warehouse=warehouse),
        ],
    )
    stock_row = StockMovement.objects.get(business=business, item=item)
    cash_row = CashMovement.objects.get(business=business, financial_account=cash)
    assert connections["default"].vendor == "postgresql"

    targets = [
        ("core_auditevent", event.pk),
        ("inventory_stockmovement", stock_row.pk),
        ("treasury_cashmovement", cash_row.pk),
        ("ledger_journalline", entry.lines.first().pk),
    ]
    for table, row_id in targets:
        for statement in (f"UPDATE {table} SET id = id WHERE id = %s", f"DELETE FROM {table} WHERE id = %s"):
            with pytest.raises(DatabaseError):
                with transaction.atomic(), connections["default"].cursor() as cursor:
                    cursor.execute(statement, [row_id])
    for statement, params in (
        ("UPDATE ledger_journalentry SET description = %s WHERE id = %s", ["tampered", entry.pk]),
        ("DELETE FROM ledger_journalentry WHERE id = %s", [entry.pk]),
    ):
        with pytest.raises(DatabaseError):
            with transaction.atomic(), connections["default"].cursor() as cursor:
                cursor.execute(statement, params)
    assert customer.pk


@pytest.mark.django_db(transaction=True)
def test_posted_entry_legal_reverse_transition_is_allowed(business, manager_user, stage8_ledger):
    fy, debit, credit = stage8_ledger
    entry = _post_balanced_entry(business, manager_user, fy, debit, credit, 200)
    reversal = reverse_journal_entry(entry=entry, effective_date=fy.start_date, reason="آزمون stage 8", actor=manager_user)
    entry.refresh_from_db()
    assert entry.status == JournalEntry.STATUS_REVERSED
    assert reversal.status == JournalEntry.STATUS_POSTED


@pytest.mark.django_db(transaction=True)
def test_deferred_constraint_trigger_rejects_unbalanced_posted_entry(business, manager_user, stage8_ledger):
    fy, account, _ = stage8_ledger
    entry = JournalEntry.objects.create(
        business=business, fiscal_year=fy, effective_date=fy.start_date,
        description="unbalanced raw test", status=JournalEntry.STATUS_DRAFT,
        created_by=manager_user,
    )
    with pytest.raises(DatabaseError):
        with transaction.atomic(), connections["default"].cursor() as cursor:
            cursor.execute(
                "UPDATE ledger_journalentry SET number=99999, posted_at=%s, posted_by_id=%s, status='posted' WHERE id=%s",
                [datetime.now(timezone.utc), manager_user.pk, entry.pk],
            )
            cursor.execute(
                "INSERT INTO ledger_journalline (journal_entry_id,line_no,account_id,debit,credit,description,dimension_type,dimension_id,rule_code) VALUES (%s,1,%s,101,0,'','none',NULL,'')",
                [entry.pk, account.pk],
            )


@pytest.mark.django_db(transaction=True)
def test_login_lockout_after_five_failures_and_password_not_audited(client):
    for attempt in range(5):
        response = client.post(
            reverse("core:login"),
            {"username": "stage8-fake-user", "password": f"not-a-password-{attempt}"},
            REMOTE_ADDR="192.0.2.45",
        )
        assert response.status_code == 200
    assert login_is_locked("STAGE8-FAKE-USER", "192.0.2.45")
    assert AuditEvent.objects.filter(event_type="login_failed", ip_address="192.0.2.45").count() == 5
    assert not AuditEvent.objects.filter(details__contains="not-a-password").exists()
    blocked = client.post(
        reverse("core:login"),
        {"username": "stage8-fake-user", "password": "another-never-log"},
        REMOTE_ADDR="192.0.2.45",
    )
    assert blocked.status_code == 200
    assert AuditEvent.objects.filter(event_type="login_locked", ip_address="192.0.2.45").exists()
    assert not AuditEvent.objects.filter(details__contains="another-never-log").exists()


@pytest.mark.django_db(transaction=True)
def test_self_service_session_revocation_endpoint_audits_and_logs_out(client, manager_user, business):
    client.force_login(manager_user)
    session_key = client.session.session_key
    response = client.post(reverse("core:revoke_sessions"))
    assert response.status_code == 302
    assert response.url == reverse("core:login")
    assert not Session.objects.filter(session_key=session_key).exists()
    assert AuditEvent.objects.filter(event_type="sessions_revoked", actor=manager_user, business=business).exists()


@pytest.mark.django_db(transaction=True)
def test_manager_can_revoke_target_user_sessions(client, manager_user, accountant_user, business):
    client.force_login(manager_user)
    target_client = __import__("django.test", fromlist=["Client"]).Client()
    target_client.force_login(accountant_user)
    target_key = target_client.session.session_key
    response = client.post(reverse("core:revoke_sessions"), {"user_id": accountant_user.pk})
    assert response.status_code == 302
    assert not Session.objects.filter(session_key=target_key).exists()
    assert AuditEvent.objects.filter(event_type="sessions_revoked", actor=manager_user, resource_id=str(accountant_user.pk)).exists()


@pytest.mark.django_db
def test_security_settings_and_vps_hosts():
    assert settings.SESSION_COOKIE_HTTPONLY is True
    assert settings.CSRF_COOKIE_HTTPONLY is True
    assert settings.SECURE_CONTENT_TYPE_NOSNIFF is True
    assert settings.X_FRAME_OPTIONS == "DENY"
    assert settings.SECURE_REFERRER_POLICY == "same-origin"
    assert "194.60.231.142" in settings.ALLOWED_HOSTS
    assert "127.0.0.1" in settings.ALLOWED_HOSTS
    assert settings.HESABB_SECURE_SSL is False


def test_pwa_rtl_viewport_and_static_only_worker():
    root = Path(__file__).resolve().parents[1]
    template = (root / "templates/base.html").read_text(encoding="utf-8")
    shell = (root / "static/js/hesabb_shell.js").read_text(encoding="utf-8")
    worker = (root / "static/sw.js").read_text(encoding="utf-8")
    assert 'dir="rtl"' in template
    assert 'name="viewport"' in template
    assert "navigator.serviceWorker.register" in shell
    # base.html must load hesabb_shell.js (and before Alpine — the
    # dashboard sheet only works if the shell component is registered
    # before Alpine starts; CodeRabbit PR #3, round 2).
    assert "hesabb_shell.js" in template
    assert (root / "static/manifest.webmanifest").is_file()
    assert "request.method !== 'GET'" in worker
    assert "url.pathname.startsWith(STATIC_PREFIX)" in worker
    assert "localStorage.clear()" in shell and "sessionStorage.clear()" in shell
    assert "lg:" in template or "md:" in template


@pytest.mark.django_db(transaction=True)
def test_new_fiscal_year_counter_concurrent_first_insert(business):
    def allocate(_):
        try:
            return DocumentCounter.next_number(business.pk, "journal", 140599)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=8) as pool:
        values = list(pool.map(allocate, range(24)))
    assert sorted(values) == list(range(1, 25))


@pytest.mark.django_db(transaction=True)
def test_concurrent_cash_payment_blocks_overdraft(business, manager_user, accountant_user, stage8_ledger):
    fy, _, _ = stage8_ledger
    cash = create_financial_account(
        business=business, account_type=FinancialAccount.TYPE_CASH,
        name="صندوق پرداخت همزمان", actor=manager_user,
    )
    vendor = Party.objects.create(business=business, name="فروشنده همزمان", is_vendor=True)
    post_opening_balance(
        business=business, effective_date=fy.start_date, actor=manager_user,
        lines=[OpeningLineInput(line_kind=OpeningBatchLine.KIND_CASH_BANK, amount_rial=500000, financial_account=cash)],
    )
    def pay(index):
        try:
            post_cash_transaction(
                business=business, tx_type=CashTransaction.TX_PAYMENT,
                effective_date=fy.start_date, amount_rial=400000,
                actor=accountant_user, financial_account=cash, contra_account="6108",
                party=vendor, idempotency_key=f"stage8-concurrent-payment-{index}", confirm_warnings=True,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay, range(2)))
    assert sorted(results) == ["ok", "rejected"]


@pytest.mark.django_db
def test_stage4_concurrent_last_unit_acceptance_exists():
    source = Path(__file__).with_name("test_stage4_commerce_inventory.py").read_text(encoding="utf-8")
    assert "test_t24_concurrent_stock_sale_last_unit" in source

"""Phase 4 TDD Red/Green Tests for Fix-16 through Fix-19."""

from __future__ import annotations

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from apps.commerce.models import Invoice
from apps.commerce.services import (
    InvoiceLineInput,
    create_party,
    post_invoice,
    reverse_invoice,
)
from apps.core.models import AuditEvent, Business, BusinessMembership, Role
from apps.core.permissions import ROLE_ACCOUNTANT, ROLE_MANAGER, ROLE_OPERATOR
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item
from apps.inventory.services import (
    StockCountLineInput,
    create_item,
    ensure_default_warehouse,
    post_stock_count,
)
from apps.ledger.models import Account, JournalLine
from apps.ledger.reports import trial_balance_report
from apps.ledger.services import (
    JournalLineInput,
    create_fiscal_year,
    post_journal_entry,
    seed_default_coa,
)
from tests.test_fix00_integrity import _exec_as_migrator
from apps.reporting.closing import close_fiscal_year, reopen_fiscal_year
from apps.reporting.integrity import check_integrity
from apps.reporting.reconciliation import control_reconciliation_report
from apps.reporting.services import party_balances_report, party_statement_report
from apps.treasury.allocations import allocate_amount, release_allocation
from apps.treasury.models import Allocation, CashTransaction, FinancialAccount
from apps.treasury.services import (
    OpeningLineInput,
    create_financial_account,
    post_cash_transaction,
    post_opening_balance,
    reverse_opening_balance,
)


def _setup_p4_env(code: str, mgr, acc, op=None):
    roles = Role.ensure_defaults()
    biz = Business.objects.create(name=f"کسب‌وکار {code}", code=code)
    BusinessMembership.objects.create(business=biz, user=mgr, role=roles[ROLE_MANAGER], is_active=True)
    BusinessMembership.objects.create(business=biz, user=acc, role=roles[ROLE_ACCOUNTANT], is_active=True)
    if op is not None:
        BusinessMembership.objects.create(business=biz, user=op, role=roles[ROLE_OPERATOR], is_active=True)

    seed_default_coa(biz, mgr)
    fy1405 = create_fiscal_year(
        business=biz,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=mgr,
    )
    fy1406 = create_fiscal_year(
        business=biz,
        name="۱۴۰۶",
        start_date=jalali_to_gregorian("1406/01/01"),
        end_date=jalali_to_gregorian("1406/12/29"),
        actor=mgr,
    )
    wh = ensure_default_warehouse(biz)
    cash = create_financial_account(
        business=biz,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق فاز۴",
        actor=mgr,
    )
    cust = create_party(business=biz, name="مشتری فاز۴", is_customer=True, actor=acc)
    cust2 = create_party(business=biz, name="مشتری دوم فاز۴", is_customer=True, actor=acc)
    goods = create_item(
        business=biz,
        item_type=Item.TYPE_GOODS,
        code="P4-01",
        name="کالای فاز۴",
        actor=acc,
    )
    post_opening_balance(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/01"),
        lines=[
            OpeningLineInput(line_kind="cash_bank", financial_account=cash, amount_rial=1_000_000),
            OpeningLineInput(line_kind="inventory", item=goods, warehouse=wh, qty_milli=10_000, amount_rial=1_000_000),
        ],
        actor=mgr,
    )
    return {
        "business": biz,
        "fy1405": fy1405,
        "fy1406": fy1406,
        "wh": wh,
        "cash": cash,
        "customer": cust,
        "customer2": cust2,
        "goods": goods,
    }


@pytest.mark.django_db
def test_fix16_as_of_date_party_statement_after_next_year_reversal(manager_user, accountant_user):
    """Fix-16: Sales 500k in 1405/07/10, reversed in 1406/01/15 -> 1405 statement still shows 500k & 1405 reconciled."""
    env = _setup_p4_env("p4-fix16", manager_user, accountant_user)
    biz = env["business"]
    fy1405 = env["fy1405"]
    fy1406 = env["fy1406"]
    cust = env["customer"]
    goods = env["goods"]

    sale = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/07/10"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=5_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )
    close_fiscal_year(business=biz, fiscal_year=fy1405, next_fiscal_year=fy1406, actor=manager_user)
    reopen_fiscal_year(
        business=biz,
        fiscal_year=fy1405,
        reason="بازکردن برای معکوس در سال بعد",
        actor=manager_user,
    )
    reverse_invoice(
        invoice=sale,
        effective_date=jalali_to_gregorian("1406/01/15"),
        reason="معکوس در ۱۴۰۶",
        actor=accountant_user,
    )

    stmt = party_statement_report(
        fiscal_year=fy1405,
        party=cust,
        date_to=jalali_to_gregorian("1405/12/29"),
    )
    assert stmt["ending_ar"] == 500_000
    rec = control_reconciliation_report(fiscal_year=fy1405)
    assert rec["all_reconciled"] is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.skip_integrity
def test_fix16_detailed_reconciliation_catches_dimension_mismatch(manager_user, accountant_user):
    """Fix-16: Detailed reconciliation catches wrong party dimension even when total 1104 matches."""
    env = _setup_p4_env("p4-fix16-dim", manager_user, accountant_user)
    biz = env["business"]
    fy1405 = env["fy1405"]
    cust = env["customer"]
    cust2 = env["customer2"]
    goods = env["goods"]

    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/02/01"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    # Swap dimension_id on 1104 line via migrator role so total 1104 is unchanged but party dimension mismatches
    line_1104 = JournalLine.objects.get(
        journal_entry=inv.journal_entry,
        account__code="1104",
    )
    _exec_as_migrator(
        "UPDATE ledger_journalline SET dimension_id = %s WHERE id = %s",
        [cust2.id, line_1104.id],
    )
    rec = control_reconciliation_report(fiscal_year=fy1405)
    assert rec["all_reconciled"] is False
    assert len(rec.get("detail_mismatches", [])) >= 1


@pytest.mark.django_db
def test_fix17_trial_balance_p20_in_opening_not_turnover_and_level4(manager_user, accountant_user):
    """Fix-17: P-20 appears in opening column (not turnover) of 6-column TB; level=4 tafsili supported."""
    env = _setup_p4_env("p4-fix17", manager_user, accountant_user)
    biz = env["business"]
    fy1405 = env["fy1405"]
    fy1406 = env["fy1406"]
    cust = env["customer"]
    goods = env["goods"]

    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/02/01"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    close_fiscal_year(business=biz, fiscal_year=fy1405, next_fiscal_year=fy1406, actor=manager_user)

    tb = trial_balance_report(
        fiscal_year=fy1406,
        level=3,
        columns=6,
        date_from=jalali_to_gregorian("1406/01/01"),
        date_to=jalali_to_gregorian("1406/12/29"),
    )
    row_1101 = next(r for r in tb["rows"] if r.code == "1101")
    assert row_1101.opening_debit == 1_000_000
    assert row_1101.period_debit == 0
    assert row_1101.period_credit == 0

    tb4 = trial_balance_report(
        fiscal_year=fy1406,
        level=4,
        columns=6,
        date_from=jalali_to_gregorian("1406/01/01"),
        date_to=jalali_to_gregorian("1406/12/29"),
    )
    assert any(r.code == "1104" and r.opening_debit == 200_000 for r in tb4["rows"])


@pytest.mark.django_db
def test_fix18_operator_blocked_403_on_ledger_views(client, manager_user, accountant_user, operator_user):
    """Fix-18: Operator gets 403 + AuditEvent on trial_balance, journal_book, account_turnover, entry_detail."""
    env = _setup_p4_env("p4-fix18", manager_user, accountant_user, operator_user)
    biz = env["business"]
    acc_1101 = Account.objects.get(business=biz, code="1101")
    je = biz.journal_entries.first()

    client.force_login(operator_user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    for url in (
        reverse("ledger:report_trial_balance"),
        reverse("ledger:report_journal"),
        reverse("ledger:report_turnover") + f"?account_id={acc_1101.id}",
        reverse("ledger:entry_detail", args=[je.id]),
    ):
        resp = client.get(url)
        assert resp.status_code == 403
    assert AuditEvent.objects.filter(
        business=biz, actor=operator_user, status=AuditEvent.STATUS_REJECTED
    ).count() >= 4


@pytest.mark.django_db
def test_fix19_operator_restrictions_and_default_discount_cap(manager_user, accountant_user, operator_user):
    """Fix-19: Operator blocked from stock count & owner equity; accountant blocked from owner equity; default cap=10."""
    env = _setup_p4_env("p4-fix19", manager_user, accountant_user, operator_user)
    biz = env["business"]
    cash = env["cash"]
    cust = env["customer"]
    goods = env["goods"]

    assert biz.operator_discount_cap_pct == 10

    with pytest.raises(PermissionDenied):
        post_stock_count(
            business=biz,
            effective_date=jalali_to_gregorian("1405/02/01"),
            lines=[StockCountLineInput(item=goods, counted_qty_milli=10_000)],
            actor=operator_user,
        )

    with pytest.raises(PermissionDenied):
        post_cash_transaction(
            business=biz,
            tx_type=CashTransaction.TX_OWNER_DRAW,
            effective_date=jalali_to_gregorian("1405/02/01"),
            amount_rial=50_000,
            financial_account=cash,
            actor=operator_user,
        )

    with pytest.raises(PermissionDenied):
        post_cash_transaction(
            business=biz,
            tx_type=CashTransaction.TX_OWNER_DRAW,
            effective_date=jalali_to_gregorian("1405/02/01"),
            amount_rial=50_000,
            financial_account=cash,
            actor=accountant_user,
        )

    # 15% discount by operator -> rejected
    with pytest.raises(ValidationError):
        post_invoice(
            business=biz,
            invoice_type=Invoice.TYPE_SALES,
            effective_date=jalali_to_gregorian("1405/02/01"),
            party=cust,
            lines=[
                InvoiceLineInput(
                    item=goods,
                    qty_milli=1_000,
                    unit_price_rial=100_000,
                    line_discount_rial=15_000,
                )
            ],
            actor=operator_user,
        )

    # Allocation release by operator -> PermissionDenied (requires reverse_document)
    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/02/01"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )
    rcpt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/02/01"),
        amount_rial=100_000,
        financial_account=cash,
        party=cust,
        actor=accountant_user,
    )
    alloc = allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv.id,
        amount_rial=100_000,
        actor=accountant_user,
    )
    with pytest.raises(PermissionDenied):
        release_allocation(allocation=alloc, reason="تلاش اپراتور", actor=operator_user)
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix17b_1_virtual_opening_rolls_pl_to_3103(manager_user, accountant_user):
    """Fix-17b: Unclosed prior-year P&L (groups 4,5,6) rolls net into 3103 in virtual opening."""
    roles = Role.ensure_defaults()
    biz = Business.objects.create(name="تست سودانباشته مجازی", code="p4-fix17b-1")
    BusinessMembership.objects.create(business=biz, user=manager_user, role=roles[ROLE_MANAGER], is_active=True)
    BusinessMembership.objects.create(business=biz, user=accountant_user, role=roles[ROLE_ACCOUNTANT], is_active=True)
    seed_default_coa(biz, manager_user)
    fy1405 = create_fiscal_year(
        business=biz,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    fy1406 = create_fiscal_year(
        business=biz,
        name="۱۴۰۶",
        start_date=jalali_to_gregorian("1406/01/01"),
        end_date=jalali_to_gregorian("1406/12/29"),
        actor=manager_user,
    )
    wh = ensure_default_warehouse(biz)
    cust = create_party(business=biz, name="مشتری", is_customer=True, actor=accountant_user)
    goods = create_item(business=biz, item_type=Item.TYPE_GOODS, code="G-17B", name="کالا", actor=accountant_user)
    post_opening_balance(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/01"),
        lines=[OpeningLineInput(line_kind="inventory", item=goods, warehouse=wh, qty_milli=10_000, amount_rial=6_000_000)],
        actor=manager_user,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/05/01"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=1_000_000)],
        actor=accountant_user,
    )

    tb_unclosed = trial_balance_report(
        fiscal_year=fy1406,
        level=3,
        columns=6,
        date_from=jalali_to_gregorian("1406/01/01"),
        date_to=jalali_to_gregorian("1406/12/29"),
    )
    codes = {r.code: r for r in tb_unclosed["rows"]}
    assert "4101" not in codes
    assert "5101" not in codes
    assert codes["3103"].opening_credit == 4_000_000
    assert tb_unclosed["totals"]["opening_debit"] == tb_unclosed["totals"]["opening_credit"]
    assert tb_unclosed["totals"]["ending_debit"] == tb_unclosed["totals"]["ending_credit"]

    close_fiscal_year(business=biz, fiscal_year=fy1405, next_fiscal_year=fy1406, actor=manager_user)
    tb_closed = trial_balance_report(
        fiscal_year=fy1406,
        level=3,
        columns=6,
        date_from=jalali_to_gregorian("1406/01/01"),
        date_to=jalali_to_gregorian("1406/12/29"),
    )
    codes_closed = {r.code: r for r in tb_closed["rows"]}
    assert "4101" not in codes_closed
    assert "5101" not in codes_closed
    assert codes_closed["3103"].opening_credit == 4_000_000
    assert tb_closed["totals"] == tb_unclosed["totals"]


@pytest.mark.django_db
def test_fix17b_2_reversed_p18_stays_in_opening_not_turnover(manager_user, accountant_user):
    """Fix-17b: Reversed P-18 and its reversal stay in Opening column, not Turnover."""
    roles = Role.ensure_defaults()
    biz = Business.objects.create(name="تست معکوس افتتاحیه", code="p4-fix17b-2")
    BusinessMembership.objects.create(business=biz, user=manager_user, role=roles[ROLE_MANAGER], is_active=True)
    seed_default_coa(biz, manager_user)
    fy1405 = create_fiscal_year(
        business=biz,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    cash = create_financial_account(
        business=biz, account_type=FinancialAccount.TYPE_CASH, name="صندوق", actor=manager_user
    )
    batch1 = post_opening_balance(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/01"),
        lines=[OpeningLineInput(line_kind="cash_bank", financial_account=cash, amount_rial=1_000_000)],
        actor=manager_user,
    )
    reverse_opening_balance(
        batch=batch1,
        effective_date=jalali_to_gregorian("1405/01/05"),
        reason="اصلاح افتتاحیه",
        actor=manager_user,
    )
    post_opening_balance(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/06"),
        lines=[OpeningLineInput(line_kind="cash_bank", financial_account=cash, amount_rial=1_500_000)],
        actor=manager_user,
    )

    tb = trial_balance_report(
        fiscal_year=fy1405,
        level=3,
        columns=6,
        date_from=jalali_to_gregorian("1405/01/01"),
        date_to=jalali_to_gregorian("1405/12/29"),
    )
    row_1101 = next(r for r in tb["rows"] if r.code == "1101")
    assert row_1101.opening_debit == 1_500_000
    assert row_1101.period_debit == 0
    assert row_1101.period_credit == 0
    assert row_1101.ending_debit == 1_500_000


@pytest.mark.django_db
def test_fix17b_3_opening_party_balance_reversal_as_of_date(manager_user, accountant_user):
    """Fix-17b: OpeningPartyBalance follows reversal_date in statement & party_balances_report."""
    roles = Role.ensure_defaults()
    biz = Business.objects.create(name="تست تاریخچه افتتاحیه طرف‌حساب", code="p4-fix17b-3")
    BusinessMembership.objects.create(business=biz, user=manager_user, role=roles[ROLE_MANAGER], is_active=True)
    BusinessMembership.objects.create(business=biz, user=accountant_user, role=roles[ROLE_ACCOUNTANT], is_active=True)
    seed_default_coa(biz, manager_user)
    fy1405 = create_fiscal_year(
        business=biz,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    cust = create_party(business=biz, name="مشتری افتتاحیه", is_customer=True, actor=accountant_user)
    batch = post_opening_balance(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/01"),
        lines=[OpeningLineInput(line_kind="party", party=cust, party_account_code="1104", direction="debit", amount_rial=300_000)],
        actor=manager_user,
    )
    reverse_opening_balance(
        batch=batch,
        effective_date=jalali_to_gregorian("1405/03/01"),
        reason="معکوس افتتاحیه مشتری",
        actor=manager_user,
    )

    d_before = jalali_to_gregorian("1405/02/31")
    d_after = jalali_to_gregorian("1405/03/01")

    stmt_before = party_statement_report(fiscal_year=fy1405, party=cust, date_to=d_before)
    assert stmt_before["ending_ar"] == 300_000
    bal_before = party_balances_report(fiscal_year=fy1405, as_of_date=d_before)
    row_before = next((r for r in bal_before["rows"] if r["party"].id == cust.id), None)
    assert row_before is not None and row_before["ar_balance"] == 300_000

    stmt_after = party_statement_report(fiscal_year=fy1405, party=cust, date_to=d_after)
    assert stmt_after["ending_ar"] == 0
    bal_after = party_balances_report(fiscal_year=fy1405, as_of_date=d_after)
    row_after = next((r for r in bal_after["rows"] if r["party"].id == cust.id), None)
    assert row_after is None or row_after["ar_balance"] == 0

    assert control_reconciliation_report(fiscal_year=fy1405)["all_reconciled"] is True

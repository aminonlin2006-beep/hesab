"""PostgreSQL tests for Stage 7: Fiscal Year Pre-Close Checklist, P-19/P-20 Closing, Reopen & Continuity (T-23)."""

from __future__ import annotations

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.db.models import Sum
from django.urls import reverse

from apps.commerce.models import Invoice, OpeningPartyBalance
from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
from apps.core.models import AuditEvent, Business, SettingChange
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockCount, StockMovement
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine
from apps.ledger.reports import trial_balance_report
from apps.ledger.services import (
    JournalLineInput,
    create_draft_journal_entry,
    create_fiscal_year,
    post_journal_entry,
    seed_default_coa,
)
from apps.reporting.closing import (
    close_fiscal_year,
    preview_close_fiscal_year,
    reopen_fiscal_year,
)
from apps.reporting.reconciliation import control_reconciliation_report
from apps.reporting.services import (
    dashboard_kpis,
    party_balances_report,
    simple_balance_sheet_report,
    simple_income_statement_report,
)
from apps.treasury.models import (
    Allocation,
    CashMovement,
    CashTransaction,
    FinancialAccount,
    OpeningBatchLine,
)
from apps.treasury.services import (
    OpeningLineInput,
    allocate_amount,
    create_financial_account,
    post_cash_sale_invoice,
    post_cash_transaction,
    post_opening_balance,
)


@pytest.fixture
def s7_env(db, business, manager_user, accountant_user, operator_user):
    seed_default_coa(business, manager_user)
    fy1 = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۴",
        start_date=jalali_to_gregorian("1404/01/01"),
        end_date=jalali_to_gregorian("1404/12/29"),
        actor=manager_user,
    )
    fy2 = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    wh = ensure_default_warehouse(business)
    cash_acc = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق اصلی",
        actor=accountant_user,
    )
    bank_acc = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_BANK,
        name="بانک ملت",
        account_number="1122334455",
        actor=accountant_user,
    )
    customer = create_party(
        business=business,
        name="مشتری کیان",
        is_customer=True,
        is_vendor=False,
        actor=accountant_user,
    )
    vendor = create_party(
        business=business,
        name="تامین‌کننده سپهر",
        is_customer=False,
        is_vendor=True,
        actor=accountant_user,
    )
    goods = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="501",
        name="هارد اس‌اس‌دی",
        default_sale_price=3_000_000,
        actor=accountant_user,
    )
    business.pos_settlement_account_code = Business.POS_IN_TRANSIT
    business.save(update_fields=["pos_settlement_account_code"])

    # Seed realistic Year 1 activity
    d0 = jalali_to_gregorian("1404/01/05")
    d1 = jalali_to_gregorian("1404/02/10")
    d2 = jalali_to_gregorian("1404/06/15")

    post_opening_balance(
        business=business,
        effective_date=d0,
        lines=[
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_CASH_BANK,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=15_000_000,
                financial_account=cash_acc,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_CASH_BANK,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=40_000_000,
                financial_account=bank_acc,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_PARTY,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=5_000_000,
                party=customer,
                party_account_code="1104",
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_PARTY,
                direction=OpeningBatchLine.DIR_CREDIT,
                amount_rial=6_000_000,
                party=vendor,
                party_account_code="2101",
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=20_000_000,
                item=goods,
                warehouse=wh,
                qty_milli=10_000,  # @ 2,000,000 each
            ),
        ],
        actor=accountant_user,
    )

    purch = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=d1,
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=2_200_000)],
        actor=accountant_user,
    )
    sale1 = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=d2,
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=6_000, unit_price_rial=3_000_000)],
        actor=accountant_user,
    )
    # Also one POS sale leaving 1,500,000 in 1103 in_transit
    post_cash_sale_invoice(
        business=business,
        effective_date=d2,
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=500, unit_price_rial=3_000_000)] if False else [
            InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=3_000_000)
        ],
        financial_account=bank_acc,
        method=CashTransaction.METHOD_POS,
        actor=accountant_user,
    )
    rcpt = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=d2,
        amount_rial=8_000_000,
        financial_account=bank_acc,
        method=CashTransaction.METHOD_BANK_TRANSFER,
        party=customer,
        actor=accountant_user,
    )
    allocate_amount(
        business=business,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=sale1.id,
        amount_rial=8_000_000,
        actor=accountant_user,
    )
    pmt = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=d2,
        amount_rial=10_000_000,
        financial_account=bank_acc,
        method=CashTransaction.METHOD_BANK_TRANSFER,
        party=vendor,
        actor=accountant_user,
    )
    allocate_amount(
        business=business,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=pmt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=purch.id,
        amount_rial=10_000_000,
        actor=accountant_user,
    )
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_EXPENSE_CASH,
        effective_date=d2,
        amount_rial=1_000_000,
        financial_account=cash_acc,
        method=CashTransaction.METHOD_CASH,
        contra_account="6102",
        description="هزینه اجاره",
        actor=accountant_user,
    )

    return {
        "business": business,
        "fy1": fy1,
        "fy2": fy2,
        "wh": wh,
        "cash_acc": cash_acc,
        "bank_acc": bank_acc,
        "customer": customer,
        "vendor": vendor,
        "goods": goods,
        "manager": manager_user,
        "accountant": accountant_user,
        "operator": operator_user,
    }


@pytest.mark.django_db
def test_t23_blocking_checks_and_atomic_fiscal_year_closing(s7_env):
    """T-23: Pre-close blocking checks (drafts & control diff), P-19/P-20 closing, subledger continuity, zero dupes."""
    biz = s7_env["business"]
    fy1 = s7_env["fy1"]
    fy2 = s7_env["fy2"]
    mgr = s7_env["manager"]
    acc = s7_env["accountant"]

    # Non-manager blocked with PermissionDenied
    with pytest.raises(PermissionDenied):
        close_fiscal_year(business=biz, fiscal_year=fy1, actor=acc)

    # 1. Blocking Check 1: Drafts across JournalEntry, Invoice, CashTransaction, StockCount block closing
    draft_je = create_draft_journal_entry(
        business=biz,
        effective_date=jalali_to_gregorian("1404/11/01"),
        description="پیش‌نویس سند",
        lines=[
            JournalLineInput(account="6107", debit=100_000),
            JournalLineInput(account="2103", credit=100_000),
        ],
        actor=acc,
        fiscal_year=fy1,
    )
    draft_inv = Invoice.objects.create(
        business=biz,
        fiscal_year=fy1,
        warehouse=s7_env["wh"],
        invoice_type=Invoice.TYPE_SALES,
        status=Invoice.STATUS_DRAFT,
        effective_date=jalali_to_gregorian("1404/11/02"),
        party=s7_env["customer"],
        created_by=acc,
    )
    draft_tx = CashTransaction.objects.create(
        business=biz,
        fiscal_year=fy1,
        tx_type=CashTransaction.TX_EXPENSE_CASH,
        status=CashTransaction.STATUS_DRAFT,
        effective_date=jalali_to_gregorian("1404/11/03"),
        amount_rial=50_000,
        financial_account=s7_env["cash_acc"],
        created_by=acc,
    )
    draft_sc = StockCount.objects.create(
        business=biz,
        fiscal_year=fy1,
        warehouse=s7_env["wh"],
        status=StockCount.STATUS_DRAFT,
        effective_date=jalali_to_gregorian("1404/11/04"),
        created_by=acc,
    )

    chk = preview_close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    assert chk["can_close"] is False
    assert len(chk["blocking_drafts"]) == 4
    with pytest.raises(ValidationError):
        close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)

    # Remove drafts cleanly
    JournalLine.objects.filter(journal_entry=draft_je).delete()
    draft_je.delete()
    draft_inv.delete()
    draft_tx.delete()
    draft_sc.delete()

    # 2. Blocking Check 3: Control reconciliation mismatch blocks closing
    # Inject a temporary cash movement discrepancy inside a rolled-back savepoint
    from django.db import transaction

    with transaction.atomic():
        CashMovement.objects.create(
            business=biz,
            financial_account=s7_env["cash_acc"],
            bucket=CashMovement.BUCKET_SETTLED,
            effective_date=jalali_to_gregorian("1404/11/10"),
            direction=CashMovement.DIR_IN,
            amount_rial=1_000,
            method=CashMovement.METHOD_OTHER,
            source_type="synthetic_test",
            source_id=999999,
            source_line_id=1,
        )
        chk_bad = preview_close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
        assert chk_bad["can_close"] is False
        assert chk_bad["reconciliation_ok"] is False
        assert any(m.code == "1101" and m.diff == -1_000 for m in chk_bad["mismatches"])
        with pytest.raises(ValidationError):
            close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
        transaction.set_rollback(True)

    # Record expected net profit & subledger counts BEFORE close
    inc_before = simple_income_statement_report(fiscal_year=fy1)
    expected_net_profit = inc_before["net_profit"]
    assert expected_net_profit > 0

    pre_sm_count = StockMovement.objects.filter(business=biz).count()
    pre_cm_count = CashMovement.objects.filter(business=biz).count()
    pre_opb_count = OpeningPartyBalance.objects.filter(business=biz).count()

    # 3. Execute atomic close (P-19 + P-20)
    res = close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    p19 = res["p19"]
    p20 = res["p20"]
    assert res["generation"] == 1
    assert p19 is not None and p19.entry_role == JournalEntry.ROLE_CLOSING and p19.rule_code == "P-19"
    assert p20 is not None and p20.entry_role == JournalEntry.ROLE_OPENING and p20.rule_code == "P-20"
    assert p19.effective_date == fy1.end_date
    assert p20.effective_date == fy2.start_date

    fy1.refresh_from_db()
    fy2.refresh_from_db()
    biz.refresh_from_db()
    assert fy1.status == FiscalYear.STATUS_CLOSED
    assert fy1.closing_entry_id == p19.id
    assert fy2.opening_entry_id == p20.id
    assert biz.lock_date == fy1.end_date

    # Zero subledger rows created by P-20
    assert StockMovement.objects.filter(business=biz).count() == pre_sm_count
    assert CashMovement.objects.filter(business=biz).count() == pre_cm_count
    assert OpeningPartyBalance.objects.filter(business=biz).count() == pre_opb_count

    # Groups 4, 5, 6 and 3104 must end at ZERO in fy1 after P-19
    for prefix in ("4", "5", "6"):
        agg = JournalLine.objects.filter(
            journal_entry__business=biz,
            journal_entry__fiscal_year=fy1,
            journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
            account__code__startswith=prefix,
        ).aggregate(d=Sum("debit"), c=Sum("credit"))
        assert int(agg["d"] or 0) == int(agg["c"] or 0)

    agg_3104 = JournalLine.objects.filter(
        journal_entry__business=biz,
        journal_entry__fiscal_year=fy1,
        journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
        account__code="3104",
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    assert int(agg_3104["d"] or 0) == int(agg_3104["c"] or 0)

    # 3103 retained earnings gained exact net profit
    agg_3103 = JournalLine.objects.filter(
        journal_entry__business=biz,
        journal_entry__fiscal_year=fy1,
        journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
        account__code="3103",
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    assert (int(agg_3103["c"] or 0) - int(agg_3103["d"] or 0)) == expected_net_profit

    # Verify P-20 lines in fy2 equal ending balances of groups 1, 2, 3 preserving dimensions
    fy1_perm = (
        JournalLine.objects.filter(
            journal_entry__business=biz,
            journal_entry__fiscal_year=fy1,
            journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
            account__code__regex=r"^[123]",
        )
        .values("account__code", "dimension_type", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )
    expected_perm = {
        (r["account__code"], r["dimension_type"], r["dimension_id"]): int(r["d"] or 0) - int(r["c"] or 0)
        for r in fy1_perm
        if int(r["d"] or 0) != int(r["c"] or 0)
    }
    p20_lines = {
        (ln.account.code, ln.dimension_type, ln.dimension_id): ln.debit - ln.credit
        for ln in p20.lines.select_related("account").all()
    }
    assert p20_lines == expected_perm
    assert any(code == "1104" and dim_t == Account.DIM_PARTY and dim_id == s7_env["customer"].id for code, dim_t, dim_id in p20_lines)
    assert any(code == "1106" and dim_t == Account.DIM_ITEM and dim_id == s7_env["goods"].id for code, dim_t, dim_id in p20_lines)
    assert any(code == "1102" and dim_t == Account.DIM_BANK_ACCOUNT and dim_id == s7_env["bank_acc"].id for code, dim_t, dim_id in p20_lines)

    # Control reconciliation in BOTH fy1 AND fy2 shows 0 diff on all 6 control accounts
    rec1 = control_reconciliation_report(fiscal_year=fy1)
    rec2 = control_reconciliation_report(fiscal_year=fy2)
    assert rec1["all_reconciled"] is True
    assert rec2["all_reconciled"] is True
    assert rec2["opening_not_posted"] is False
    for it in rec1["items"] + rec2["items"]:
        assert it.diff == 0

    # Income statement in closed fy1 STILL excludes P-19 and shows true profit
    inc_after = simple_income_statement_report(fiscal_year=fy1)
    assert inc_after["total_revenue"] == inc_before["total_revenue"]
    assert inc_after["total_cogs"] == inc_before["total_cogs"]
    assert inc_after["total_operating_expenses"] == inc_before["total_operating_expenses"]
    assert inc_after["net_profit"] == expected_net_profit

    # Re-closing an already-closed year is rejected
    with pytest.raises(ValidationError):
        close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)


@pytest.mark.django_db
def test_reopen_and_reclose_fiscal_year_and_next_closed_guard(s7_env):
    """Manager reopen reverses P-19 & P-20, steps back lock_date, allows Year 1 edits, and re-closes with gen=2."""
    biz = s7_env["business"]
    fy1 = s7_env["fy1"]
    fy2 = s7_env["fy2"]
    mgr = s7_env["manager"]
    acc = s7_env["accountant"]

    res1 = close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    orig_p19 = res1["p19"]
    orig_p20 = res1["p20"]
    orig_income = simple_income_statement_report(fiscal_year=fy1)

    # Non-manager rejected
    with pytest.raises(PermissionDenied):
        reopen_fiscal_year(business=biz, fiscal_year=fy1, reason="تست", actor=acc)

    # Empty reason rejected
    with pytest.raises(ValidationError):
        reopen_fiscal_year(business=biz, fiscal_year=fy1, reason="   ", actor=mgr)

    # If fy2 is closed, reopening fy1 is rejected
    fy2.status = FiscalYear.STATUS_CLOSED
    fy2.save(update_fields=["status"])
    with pytest.raises(ValidationError):
        reopen_fiscal_year(business=biz, fiscal_year=fy1, reason="اصلاح سند", actor=mgr)
    fy2.status = FiscalYear.STATUS_OPEN
    fy2.save(update_fields=["status"])

    # Reopen fy1 cleanly
    reopen_res = reopen_fiscal_year(
        business=biz,
        fiscal_year=fy1,
        reason="اصلاح هزینه پایان سال ۱۴۰۴",
        actor=mgr,
    )
    fy1.refresh_from_db()
    fy2.refresh_from_db()
    biz.refresh_from_db()
    orig_p19.refresh_from_db()
    orig_p20.refresh_from_db()

    assert fy1.status == FiscalYear.STATUS_OPEN
    assert fy1.closing_entry is None
    assert fy2.opening_entry is None
    assert biz.lock_date is None
    assert orig_p19.status == JournalEntry.STATUS_REVERSED
    assert orig_p20.status == JournalEntry.STATUS_REVERSED
    assert reopen_res["p19_reversal"].reversed_entry_id == orig_p19.id
    assert reopen_res["p20_reversal"].reversed_entry_id == orig_p20.id
    assert SettingChange.objects.filter(business=biz, setting_key="lock_date").count() >= 2

    # Simple income statement after reopen still excludes P-19 and its reversal!
    reopened_income = simple_income_statement_report(fiscal_year=fy1)
    assert reopened_income["net_profit"] == orig_income["net_profit"]

    # Post an adjustment entry in reopened fy1 (250,000 expense)
    post_journal_entry(
        business=biz,
        effective_date=jalali_to_gregorian("1404/12/20"),
        description="هزینه اداری جامانده پایان سال",
        lines=[
            JournalLineInput(account="6107", debit=250_000),
            JournalLineInput(account="2103", credit=250_000),
        ],
        actor=acc,
        fiscal_year=fy1,
        is_manual=True,
    )

    # Re-close fy1 -> generation=2, updated 3103 & P-20, 0 reconciliation diff
    res2 = close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    assert res2["generation"] == 2
    assert res2["p19"].id != orig_p19.id
    assert res2["p20"].id != orig_p20.id
    biz.refresh_from_db()
    assert biz.lock_date == fy1.end_date

    agg_3103 = JournalLine.objects.filter(
        journal_entry__business=biz,
        journal_entry__fiscal_year=fy1,
        journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
        account__code="3103",
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    assert (int(agg_3103["c"] or 0) - int(agg_3103["d"] or 0)) == (orig_income["net_profit"] - 250_000)

    assert control_reconciliation_report(fiscal_year=fy1)["all_reconciled"] is True
    assert control_reconciliation_report(fiscal_year=fy2)["all_reconciled"] is True


@pytest.mark.django_db
def test_next_fiscal_year_before_prior_year_closes_continuity(client, s7_env):
    """Using Year 2 before Year 1 closes: opening_not_posted=True + virtual opening diff=0 -> after P-20 opening_not_posted=False & no double count."""
    biz = s7_env["business"]
    fy1 = s7_env["fy1"]
    fy2 = s7_env["fy2"]
    mgr = s7_env["manager"]
    acc = s7_env["accountant"]

    # Post sale + bank receipt in Year 2 BEFORE Year 1 closes
    d_y2 = jalali_to_gregorian("1405/01/12")
    y2_sale = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=d_y2,
        party=s7_env["customer"],
        lines=[InvoiceLineInput(item=s7_env["goods"], qty_milli=2_000, unit_price_rial=3_100_000)],
        actor=acc,
    )
    y2_rcpt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=d_y2,
        amount_rial=4_000_000,
        financial_account=s7_env["bank_acc"],
        method=CashTransaction.METHOD_BANK_TRANSFER,
        party=s7_env["customer"],
        actor=acc,
    )
    allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=y2_rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=y2_sale.id,
        amount_rial=4_000_000,
        actor=acc,
    )

    # Year 2 reports BEFORE Year 1 closes
    rec_y2_before = control_reconciliation_report(fiscal_year=fy2)
    assert rec_y2_before["opening_not_posted"] is True
    assert rec_y2_before["all_reconciled"] is True
    for it in rec_y2_before["items"]:
        assert it.diff == 0

    # Year 1 itself still reconciles cleanly even though Year 2 already has transactions
    rec_y1_before = control_reconciliation_report(fiscal_year=fy1)
    assert rec_y1_before["opening_not_posted"] is False
    assert rec_y1_before["all_reconciled"] is True

    p_bal_y2 = party_balances_report(fiscal_year=fy2)
    assert p_bal_y2["opening_not_posted"] is True
    recon_map = {it.code: it for it in rec_y2_before["items"]}
    assert p_bal_y2["total_ar"] == recon_map["1104"].subledger_balance

    bs_y2 = simple_balance_sheet_report(fiscal_year=fy2)
    assert bs_y2["opening_not_posted"] is True
    assert bs_y2["is_balanced"] is True

    tb_y2 = trial_balance_report(fiscal_year=fy2, level=Account.LEVEL_SUBSIDIARY, columns=6)
    assert tb_y2["opening_not_posted"] is True

    kpis_y2 = dashboard_kpis(fiscal_year=fy2)
    assert kpis_y2["opening_not_posted"] is True

    # Verify Persian warning badge renders on reconciliation template for fy2
    client.force_login(mgr)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()
    html = client.get(f"{reverse('reporting:reconciliation')}?fiscal_year={fy2.id}").content.decode("utf-8")
    assert "سند افتتاحیه سال مالی گذشته" in html

    # Now close Year 1 -> P-20 posted into fy2 -> opening_not_posted flips False with ZERO double-counting!
    close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    fy2.refresh_from_db()

    rec_y2_after = control_reconciliation_report(fiscal_year=fy2)
    assert rec_y2_after["opening_not_posted"] is False
    assert rec_y2_after["all_reconciled"] is True
    for it_before, it_after in zip(rec_y2_before["items"], rec_y2_after["items"]):
        assert it_after.diff == 0
        assert it_after.ledger_balance == it_before.ledger_balance
        assert it_after.subledger_balance == it_before.subledger_balance

    bs_y2_after = simple_balance_sheet_report(fiscal_year=fy2)
    assert bs_y2_after["opening_not_posted"] is False
    assert bs_y2_after["is_balanced"] is True


@pytest.mark.django_db
def test_closing_warnings_confirmation_and_rtl_ui(client, s7_env):
    """Warning check 4 requires explicit confirm_warnings=True & closing/reopen RTL UI works with proper permissions."""
    biz = s7_env["business"]
    fy1 = s7_env["fy1"]
    mgr = s7_env["manager"]
    acc = s7_env["accountant"]

    # Create negative inventory warning condition (sell 30 units when only 13 exist)
    biz.negative_inventory_policy = Business.NEG_INV_ALLOW
    biz.save(update_fields=["negative_inventory_policy"])
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1404/10/01"),
        party=s7_env["customer"],
        lines=[InvoiceLineInput(item=s7_env["goods"], qty_milli=20_000, unit_price_rial=3_000_000)],
        confirm_warnings=True,
        actor=acc,
    )

    chk = preview_close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr)
    assert chk["has_warnings"] is True
    assert len(chk["negative_provisional_stock"]) == 1
    assert chk["can_close"] is True

    # Without confirm_warnings -> rejected
    with pytest.raises(ValidationError):
        close_fiscal_year(business=biz, fiscal_year=fy1, actor=mgr, confirm_warnings=False)

    # Accountant gets 403 on closing UI
    client.force_login(acc)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()
    assert client.get(reverse("reporting:fiscal_year_close", args=[fy1.id])).status_code == 403

    # Manager loads UI, closes with confirm_warnings=1, and reopens via UI
    client.force_login(mgr)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    fys_resp = client.get(reverse("ledger:fiscal_years"))
    assert fys_resp.status_code == 200
    assert reverse("reporting:fiscal_year_close", args=[fy1.id]) in fys_resp.content.decode("utf-8")

    close_page = client.get(reverse("reporting:fiscal_year_close", args=[fy1.id]))
    assert close_page.status_code == 200
    assert 'dir="rtl"' in close_page.content.decode("utf-8")

    post_close = client.post(
        reverse("reporting:fiscal_year_close", args=[fy1.id]),
        data={
            "action": "close",
            "next_fiscal_year_id": str(s7_env["fy2"].id),
            "confirm_warnings": "1",
        },
    )
    assert post_close.status_code == 302
    fy1.refresh_from_db()
    assert fy1.status == FiscalYear.STATUS_CLOSED
    assert AuditEvent.objects.filter(
        business=biz,
        event_type="fiscal_year_closed",
        status=AuditEvent.STATUS_SUCCESS,
    ).exists()

    post_reopen = client.post(
        reverse("reporting:fiscal_year_close", args=[fy1.id]),
        data={
            "action": "reopen",
            "reason": "بازگشایی جهت آزمون رابط کاربری",
        },
    )
    assert post_reopen.status_code == 302
    fy1.refresh_from_db()
    assert fy1.status == FiscalYear.STATUS_OPEN

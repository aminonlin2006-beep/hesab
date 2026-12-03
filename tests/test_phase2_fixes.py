"""Phase 2 TDD Red/Green Tests for Fix-07 through Fix-09."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError

from apps.commerce.models import Invoice, OpeningPartyBalance
from apps.commerce.services import (
    InvoiceLineInput,
    create_party,
    post_invoice,
    reverse_invoice,
)
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.models import Account
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.integrity import check_integrity
from apps.treasury.allocations import (
    allocate_amount,
    get_invoice_open_balance,
    get_party_unused_credit_1104,
    get_party_unused_debit_2101,
    get_source_remaining_capacity,
    release_allocation,
)
from apps.treasury.models import Allocation, CashTransaction, FinancialAccount
from apps.treasury.services import (
    OpeningLineInput,
    create_financial_account,
    post_cash_transaction,
    post_opening_balance,
)


@pytest.fixture
def p2_env(db, business, manager_user, accountant_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    wh = ensure_default_warehouse(business)
    cash = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق فاز۲",
        negative_balance_policy=FinancialAccount.NEG_BLOCK,
        actor=manager_user,
    )
    customer = create_party(business=business, name="مشتری فاز۲", is_customer=True, actor=accountant_user)
    cust2 = create_party(business=business, name="مشتری پیش‌دریافت", is_customer=True, actor=accountant_user)
    vendor = create_party(business=business, name="فروشنده فاز۲", is_customer=False, is_vendor=True, actor=accountant_user)
    goods = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="P2-01",
        name="کالای تست فاز۲",
        actor=accountant_user,
    )
    # Seed 100 units @ 100,000, 10,000,000 cash, and opening AR credit 300,000 for cust2
    post_opening_balance(
        business=business,
        effective_date=jalali_to_gregorian("1405/01/01"),
        lines=[
            OpeningLineInput(line_kind="cash_bank", financial_account=cash, amount_rial=10_000_000),
            OpeningLineInput(line_kind="inventory", item=goods, warehouse=wh, qty_milli=100_000, amount_rial=10_000_000),
            OpeningLineInput(line_kind="party", party=cust2, party_account_code="1104", direction="credit", amount_rial=300_000),
        ],
        actor=manager_user,
    )
    return {
        "business": business,
        "fy": fy,
        "wh": wh,
        "cash": cash,
        "customer": customer,
        "cust2": cust2,
        "vendor": vendor,
        "goods": goods,
        "manager": manager_user,
        "accountant": accountant_user,
    }


@pytest.mark.django_db
def test_fix07_a_return_creates_real_allocation_t07(p2_env):
    """Fix-07a (T-07): Invoice 1M + Receipt 600k + Return 400k -> auto Allocation 400k & settled."""
    biz = p2_env["business"]
    cash = p2_env["cash"]
    cust = p2_env["customer"]
    goods = p2_env["goods"]
    acc = p2_env["accountant"]

    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=100_000)],
        actor=acc,
    )
    rcpt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/01/06"),
        amount_rial=600_000,
        financial_account=cash,
        party=cust,
        actor=acc,
    )
    allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv.id,
        amount_rial=600_000,
        actor=acc,
    )
    ret = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=jalali_to_gregorian("1405/01/07"),
        party=cust,
        reference_invoice=inv,
        lines=[InvoiceLineInput(reference_line=inv.lines.first(), qty_milli=4_000)],
        actor=acc,
    )
    auto_alloc = Allocation.objects.filter(
        business=biz,
        source_type=Allocation.SOURCE_RETURN_CREDIT,
        source_id=ret.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv.id,
        status=Allocation.STATUS_ACTIVE,
    ).first()
    assert auto_alloc is not None
    assert auto_alloc.amount_rial == 400_000
    bal = get_invoice_open_balance(inv)
    assert bal["open_balance"] == 0
    assert bal["settlement_status"] == "settled"


@pytest.mark.django_db
def test_fix07_b_prevent_double_consumption_and_return_reversal(p2_env):
    """Fix-07b: Settled A -> Return 400k -> allocate to B -> release R from A -> reallocate R to A -> unused=0."""
    biz = p2_env["business"]
    cash = p2_env["cash"]
    cust = p2_env["customer"]
    goods = p2_env["goods"]
    acc = p2_env["accountant"]

    inv_a = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=100_000)],
        actor=acc,
    )
    inv_b = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/06"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, unit_price_rial=100_000)],
        actor=acc,
    )
    rcpt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/01/06"),
        amount_rial=1_000_000,
        financial_account=cash,
        party=cust,
        actor=acc,
    )
    alloc_r_a = allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv_a.id,
        amount_rial=1_000_000,
        actor=acc,
    )

    ret = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=jalali_to_gregorian("1405/01/07"),
        party=cust,
        reference_invoice=inv_a,
        lines=[InvoiceLineInput(reference_line=inv_a.lines.first(), qty_milli=4_000)],
        actor=acc,
    )
    # Auto-allocation must be 0 because inv_a was already fully settled
    assert not Allocation.objects.filter(
        business=biz,
        source_type=Allocation.SOURCE_RETURN_CREDIT,
        source_id=ret.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv_a.id,
        status=Allocation.STATUS_ACTIVE,
    ).exists()
    cap, _, _ = get_source_remaining_capacity(biz, Allocation.SOURCE_RETURN_CREDIT, ret.id)
    assert cap == 400_000

    # Allocate return credit 400k to inv_b
    alloc_ret_b = allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_RETURN_CREDIT,
        source_id=ret.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv_b.id,
        amount_rial=400_000,
        actor=acc,
    )
    # Reversing return while allocated to B must be blocked
    with pytest.raises(ValidationError, match="ابتدا تسویه با اعتبار این برگشت را لغو کنید"):
        reverse_invoice(
            invoice=ret,
            effective_date=jalali_to_gregorian("1405/01/08"),
            reason="تست معکوس با تخصیص",
            actor=acc,
        )

    # Release R from A -> A open balance becomes 1,000,000!
    release_allocation(allocation=alloc_r_a, reason="تغییر تخصیص", actor=acc)
    assert get_invoice_open_balance(inv_a)["open_balance"] == 1_000_000

    # Re-allocate R 1,000,000 to A -> unused credit for customer must be 0
    allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv_a.id,
        amount_rial=1_000_000,
        actor=acc,
    )
    assert get_party_unused_credit_1104(biz, cust) == 0

    # Release alloc_ret_b so return can be reversed cleanly
    release_allocation(allocation=alloc_ret_b, reason="آزادسازی برای معکوس", actor=acc)
    reverse_invoice(
        invoice=ret,
        effective_date=jalali_to_gregorian("1405/01/09"),
        reason="معکوس مجاز",
        actor=acc,
    )
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix08_refund_fifo_and_accrued_expense_and_opening_credit(p2_env):
    """Fix-08: P-22 FIFO allocation & cap, P-11 as payment target, opening_balance_credit source."""
    biz = p2_env["business"]
    cash = p2_env["cash"]
    cust = p2_env["customer"]
    vendor = p2_env["vendor"]
    goods = p2_env["goods"]
    acc = p2_env["accountant"]
    mgr = p2_env["manager"]

    # Part 1: Invoice 1M, Receipt 1.1M (1M allocated) -> Refund 100k OK (unused=0), Refund 150k rejected
    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=100_000)],
        actor=acc,
    )
    rcpt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/01/06"),
        amount_rial=1_100_000,
        financial_account=cash,
        party=cust,
        actor=acc,
    )
    allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv.id,
        amount_rial=1_000_000,
        actor=acc,
    )
    with pytest.raises(ValidationError):
        post_cash_transaction(
            business=biz,
            tx_type=CashTransaction.TX_CUSTOMER_REFUND,
            effective_date=jalali_to_gregorian("1405/01/07"),
            amount_rial=150_000,
            financial_account=cash,
            party=cust,
            actor=acc,
        )
    refund = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_CUSTOMER_REFUND,
        effective_date=jalali_to_gregorian("1405/01/07"),
        amount_rial=100_000,
        financial_account=cash,
        party=cust,
        actor=acc,
    )
    assert get_party_unused_credit_1104(biz, cust) == 0
    assert Allocation.objects.filter(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_REFUND,
        target_id=refund.id,
        status=Allocation.STATUS_ACTIVE,
        amount_rial=100_000,
    ).exists()

    # Part 2: P-11 accrued expense with vendor 500k + Payment 500k allocated to it -> unused vendor debit = 0
    exp_acc = Account.objects.get(business=biz, code="6101")
    accrued = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
        effective_date=jalali_to_gregorian("1405/01/08"),
        amount_rial=500_000,
        party=vendor,
        contra_account=exp_acc,
        actor=acc,
    )
    pmt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=jalali_to_gregorian("1405/01/09"),
        amount_rial=500_000,
        financial_account=cash,
        party=vendor,
        actor=acc,
    )
    allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=pmt.id,
        target_type=Allocation.TARGET_ACCRUED_EXPENSE,
        target_id=accrued.id,
        amount_rial=500_000,
        actor=acc,
    )
    assert get_party_unused_debit_2101(biz, vendor) == 0

    # Part 3: Opening balance credit 1104 for cust2 -> usable as allocation source
    cust2 = p2_env["cust2"]
    opb = OpeningPartyBalance.objects.get(business=biz, party=cust2, account_code="1104")
    cap_opb, _, _ = get_source_remaining_capacity(biz, Allocation.SOURCE_OPENING_BALANCE_CREDIT, opb.id)
    assert cap_opb == 300_000
    assert get_party_unused_credit_1104(biz, cust2) == 300_000


@pytest.mark.django_db
def test_fix09_party_adjustment_p25_and_p06_fixed_asset(p2_env):
    """Fix-09: P-25 bad debt write-off (6108/1104) + allocation; P-06 credit purchase of 1201."""
    from apps.treasury.services import post_party_adjustment

    biz = p2_env["business"]
    cust = p2_env["customer"]
    vendor = p2_env["vendor"]
    goods = p2_env["goods"]
    mgr = p2_env["manager"]
    acc = p2_env["accountant"]

    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=5_000, unit_price_rial=100_000)],
        actor=acc,
    )
    bad_debt_acc = Account.objects.get(business=biz, code="6108")
    adj = post_party_adjustment(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=cust,
        direction="decrease",
        contra_account=bad_debt_acc,
        amount_rial=200_000,
        description="سوخت مطالبه",
        actor=mgr,
    )
    je_lines = {(l.account.code, l.debit, l.credit) for l in adj.journal_entry.lines.all()}
    assert ("6108", 200_000, 0) in je_lines
    assert ("1104", 0, 200_000) in je_lines

    allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_PARTY_ADJUSTMENT,
        source_id=adj.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv.id,
        amount_rial=200_000,
        actor=acc,
    )
    assert get_invoice_open_balance(inv)["open_balance"] == 300_000

    # P-06: Credit purchase of fixed asset 1201
    fixed_asset_acc = Account.objects.get(business=biz, code="1201")
    purch_asset = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/12"),
        party=vendor,
        lines=[
            InvoiceLineInput(
                expense_account=fixed_asset_acc,
                qty_milli=1_000,
                unit_price_rial=50_000_000,
                description="موتورپمپ",
            )
        ],
        actor=acc,
    )
    pa_lines = {(l.account.code, l.debit, l.credit) for l in purch_asset.journal_entry.lines.all()}
    assert ("1201", 50_000_000, 0) in pa_lines
    assert ("2101", 0, 50_000_000) in pa_lines
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix09b_reports_use_unified_open_targets_and_credit_sources(p2_env):
    """Fix-09b: open_invoices_report, party_aging_report, unallocated_advances_report use unified helpers."""
    from apps.reporting.services import (
        open_invoices_report,
        party_aging_report,
        unallocated_advances_report,
    )
    from apps.treasury.services import post_party_adjustment

    biz = p2_env["business"]
    fy = p2_env["fy"]
    cust = p2_env["customer"]
    cust2 = p2_env["cust2"]
    vendor = p2_env["vendor"]
    mgr = p2_env["manager"]
    acc = p2_env["accountant"]

    # 1. P-11 accrued expense 500,000 with vendor -> visible in party_aging_report AP
    exp_acc = Account.objects.get(business=biz, code="6101")
    post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
        effective_date=jalali_to_gregorian("1405/01/10"),
        amount_rial=500_000,
        party=vendor,
        contra_account=exp_acc,
        actor=acc,
    )

    # 2. P-25 increasing 200,000 for customer -> visible in open_invoices_report & party_aging_report AR
    other_acc = Account.objects.get(business=biz, code="4201")
    post_party_adjustment(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/11"),
        party=cust,
        direction="increase",
        contra_account=other_acc,
        amount_rial=200_000,
        description="بدهی متفرقه",
        actor=mgr,
    )

    # 3. Opening 1104 credit 300,000 (cust2) & 4. P-25 decreasing 100,000 unallocated (cust3) -> unallocated_advances_report
    cust3 = create_party(business=biz, name="مشتری تعدیل بستانکار", is_customer=True, actor=acc)
    bad_debt_acc = Account.objects.get(business=biz, code="6108")
    post_party_adjustment(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/12"),
        party=cust3,
        direction="decrease",
        contra_account=bad_debt_acc,
        amount_rial=100_000,
        description="تعدیل بستانکار",
        actor=mgr,
    )

    aging = party_aging_report(fiscal_year=fy, as_of_date=jalali_to_gregorian("1405/01/15"))
    ap_map = {r["party"].id: r["total"] for r in aging["ap_rows"]}
    ar_map = {r["party"].id: r["total"] for r in aging["ar_rows"]}
    assert ap_map.get(vendor.id) == 500_000
    assert ar_map.get(cust.id) == 200_000

    open_rep = open_invoices_report(fiscal_year=fy, party=cust)
    assert open_rep["total_open_ar"] == 200_000
    assert any(r["open_balance"] == 200_000 for r in open_rep["rows"])

    adv_rep = unallocated_advances_report(fiscal_year=fy)
    adv_by_party = {(r["party"].id, r["source_type"]): r["unallocated_amount"] for r in adv_rep["rows"]}
    assert adv_by_party.get((cust2.id, Allocation.SOURCE_OPENING_BALANCE_CREDIT)) == 300_000
    assert adv_by_party.get((cust3.id, Allocation.SOURCE_PARTY_ADJUSTMENT)) == 100_000
    assert check_integrity(biz) == []


@pytest.mark.django_db
@pytest.mark.skip_integrity
def test_fix09b_inv8_negative_integrity(p2_env):
    """Fix-09b: Inv-8 detects mismatch between (open targets - unused sources) and GL 1104/2101."""
    from django.utils import timezone
    from apps.ledger.models import JournalEntry, JournalLine

    biz = p2_env["business"]
    cust = p2_env["customer"]
    mgr = p2_env["manager"]
    fy = p2_env["fy"]

    # Create a posted journal entry with 1104[cust] without any subledger document
    je = JournalEntry.objects.create(
        business=biz,
        fiscal_year=fy,
        number=999999,
        effective_date=jalali_to_gregorian("1405/01/15"),
        description="سند نامنطبق برای تست Inv-8",
        status=JournalEntry.STATUS_POSTED,
        posted_at=timezone.now(),
        created_by=mgr,
        posted_by=mgr,
    )
    ar_acc = Account.objects.get(business=biz, code="1104")
    rev_acc = Account.objects.get(business=biz, code="4201")
    JournalLine.objects.create(
        journal_entry=je,
        line_no=1,
        account=ar_acc,
        debit=1_000,
        credit=0,
        dimension_type=Account.DIM_PARTY,
        dimension_id=cust.id,
    )
    JournalLine.objects.create(
        journal_entry=je,
        line_no=2,
        account=rev_acc,
        debit=0,
        credit=1_000,
    )
    errs = check_integrity(biz)
    assert any("[Inv-8]" in e for e in errs)

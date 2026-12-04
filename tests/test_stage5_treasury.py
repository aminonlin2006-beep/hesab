"""PostgreSQL tests for Stage 5: Treasury, Allocations, Negative Cash Guard, P-03, P-08..P-24, T-24."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.core.exceptions import ValidationError
from django.db import connections
from django.urls import reverse

from apps.commerce.models import Invoice, OpeningPartyBalance
from apps.commerce.services import (
    InvoiceLineInput,
    create_party,
    post_invoice,
    reverse_invoice,
)
from apps.core.models import AuditEvent, Business, BusinessMembership, Role, User
from apps.core.permissions import ROLE_ACCOUNTANT, ROLE_MANAGER
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.reconciliation import control_reconciliation_report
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
    get_financial_account_balance,
    get_invoice_open_balance,
    get_opening_balance_open_amount,
    get_source_remaining_capacity,
    post_cash_sale_invoice,
    post_cash_transaction,
    post_opening_balance,
    preflight_cash_transaction,
    release_allocation,
    reverse_cash_transaction,
    suggest_fifo_allocations,
    update_financial_account_negative_policy,
)


@pytest.fixture
def s5_env(db, business, manager_user, accountant_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    ensure_default_warehouse(business)
    cash_acc = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق اصلی",
        actor=accountant_user,
    )
    bank_acc = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_BANK,
        name="بانک سامان",
        account_number="1234567890",
        actor=accountant_user,
    )
    customer = create_party(
        business=business,
        name="مشتری خزانه",
        is_customer=True,
        is_vendor=False,
        actor=accountant_user,
    )
    vendor = create_party(
        business=business,
        name="فروشنده خزانه",
        is_customer=False,
        is_vendor=True,
        actor=accountant_user,
    )
    item = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="ITM-S5",
        name="کالای خزانه",
        default_sale_price=200_000,
        actor=accountant_user,
    )
    return {
        "fy": fy,
        "cash": cash_acc,
        "bank": bank_acc,
        "customer": customer,
        "vendor": vendor,
        "item": item,
    }


@pytest.mark.django_db
def test_t07_allocations_status_transitions_return_and_refund_cap(
    business, s5_env, accountant_user
):
    """T-07: Partial 600k, second receipt 500k -> 400k allocated + 100k advance; over-alloc rejected; return & P-22 cap."""
    fy = s5_env["fy"]
    cash = s5_env["cash"]
    customer = s5_env["customer"]
    vendor = s5_env["vendor"]
    item = s5_env["item"]

    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=20_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )

    # Invoice 1: 1,000,000 -> open
    inv1 = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=5_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    assert get_invoice_open_balance(inv1)["settlement_status"] == "open"
    assert get_invoice_open_balance(inv1)["open_balance"] == 1_000_000

    # Receipt 1: 600,000 -> partially_paid
    r1 = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/01/11"),
        amount_rial=600_000,
        financial_account=cash,
        party=customer,
        actor=accountant_user,
    )
    a1 = allocate_amount(
        business=business,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=r1.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv1.id,
        amount_rial=600_000,
        actor=accountant_user,
    )
    assert get_invoice_open_balance(inv1)["open_balance"] == 400_000
    assert get_invoice_open_balance(inv1)["settlement_status"] == "partially_paid"

    # Receipt 2: 500,000 -> allocating 500,000 rejected; allocating 400,000 settles inv1 with 100,000 advance credit
    r2 = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/01/12"),
        amount_rial=500_000,
        financial_account=cash,
        party=customer,
        actor=accountant_user,
    )
    with pytest.raises(ValidationError):
        allocate_amount(
            business=business,
            source_type=Allocation.SOURCE_CASH_TX,
            source_id=r2.id,
            target_type=Allocation.TARGET_INVOICE,
            target_id=inv1.id,
            amount_rial=500_000,
            actor=accountant_user,
        )

    allocate_amount(
        business=business,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=r2.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=inv1.id,
        amount_rial=400_000,
        actor=accountant_user,
    )
    assert get_invoice_open_balance(inv1)["open_balance"] == 0
    assert get_invoice_open_balance(inv1)["settlement_status"] == "settled"
    cap, _, _ = get_source_remaining_capacity(business, Allocation.SOURCE_CASH_TX, r2.id)
    assert cap == 100_000

    # P-22 Refund: up to 100,000 accepted; 150,000 rejected
    with pytest.raises(ValidationError):
        post_cash_transaction(
            business=business,
            tx_type=CashTransaction.TX_CUSTOMER_REFUND,
            effective_date=jalali_to_gregorian("1405/01/13"),
            amount_rial=150_000,
            financial_account=cash,
            party=customer,
            actor=accountant_user,
        )
    refund = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_CUSTOMER_REFUND,
        effective_date=jalali_to_gregorian("1405/01/13"),
        amount_rial=100_000,
        financial_account=cash,
        party=customer,
        actor=accountant_user,
    )
    assert refund.status == CashTransaction.STATUS_POSTED

    # Physical delete of Allocation is forbidden
    with pytest.raises(ValidationError):
        a1.delete()

    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True


@pytest.mark.django_db
def test_t08_transfer_with_fee(business, s5_env, manager_user, accountant_user):
    """T-08: Cash 5,000,000 -> transfer 2,000,000 + fee 5,000 -> Cash 2,995,000, Bank 2,000,000, 6106 Dr 5,000."""
    fy = s5_env["fy"]
    cash = s5_env["cash"]
    bank = s5_env["bank"]

    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_OWNER_CONTRIBUTION,
        effective_date=jalali_to_gregorian("1405/02/01"),
        amount_rial=5_000_000,
        financial_account=cash,
        actor=manager_user,
    )
    tr = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_TRANSFER,
        effective_date=jalali_to_gregorian("1405/02/02"),
        amount_rial=2_000_000,
        fee_rial=5_000,
        financial_account=cash,
        destination_financial_account=bank,
        actor=accountant_user,
    )
    assert get_financial_account_balance(cash) == 2_995_000
    assert get_financial_account_balance(bank) == 2_000_000

    je_6106 = tr.journal_entry.lines.get(account__code="6106")
    assert je_6106.debit == 5_000
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True


@pytest.mark.django_db
def test_t10_t18_t21_negative_cash_guard_and_backdated_check(
    business, s5_env, manager_user, accountant_user
):
    """T-10, T-18, T-21: block vs allow_with_warning, backdated future-negative check, and policy switch."""
    fy = s5_env["fy"]
    cash = s5_env["cash"]
    customer = s5_env["customer"]
    vendor = s5_env["vendor"]

    # T-10: Cash 500,000 block -> 600,000 rejected
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_OWNER_CONTRIBUTION,
        effective_date=jalali_to_gregorian("1405/03/01"),
        amount_rial=500_000,
        financial_account=cash,
        actor=manager_user,
    )
    with pytest.raises(ValidationError):
        post_cash_transaction(
            business=business,
            tx_type=CashTransaction.TX_PAYMENT,
            effective_date=jalali_to_gregorian("1405/03/02"),
            amount_rial=600_000,
            financial_account=cash,
            party=vendor,
            actor=accountant_user,
        )
    assert get_financial_account_balance(cash) == 500_000

    # Switch to allow_with_warning -> preflight does NOT consume idempotency_key; confirmed post -> -100,000
    update_financial_account_negative_policy(
        financial_account=cash,
        negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING,
        reason="مجوز تنخواه منفی",
        actor=manager_user,
    )
    pf = preflight_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=jalali_to_gregorian("1405/03/02"),
        amount_rial=600_000,
        financial_account=cash,
        party=vendor,
    )
    assert pf["can_post"] is True
    assert pf["requires_confirm"] is True

    with pytest.raises(ValidationError):
        post_cash_transaction(
            business=business,
            tx_type=CashTransaction.TX_PAYMENT,
            effective_date=jalali_to_gregorian("1405/03/02"),
            amount_rial=600_000,
            financial_account=cash,
            party=vendor,
            idempotency_key="idem-t10-key",
            confirm_warnings=False,
            actor=accountant_user,
        )

    neg_pay = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=jalali_to_gregorian("1405/03/02"),
        amount_rial=600_000,
        financial_account=cash,
        party=vendor,
        idempotency_key="idem-t10-key",
        confirm_warnings=True,
        actor=accountant_user,
    )
    assert get_financial_account_balance(cash) == -100_000
    assert AuditEvent.objects.filter(
        business=business,
        event_type="cash_tx_posted",
        resource_id=str(neg_pay.pk),
        flags__contains=["negative_cash"],
    ).exists()

    # T-21: Switch allow -> block while balance is -100,000 -> succeeds with warning; next payment blocked; receipt allowed
    update_financial_account_negative_policy(
        financial_account=cash,
        negative_balance_policy=FinancialAccount.NEG_BLOCK,
        reason="بازگشت به مسدود",
        actor=manager_user,
    )
    assert AuditEvent.objects.filter(
        business=business,
        event_type="financial_account_policy_changed",
        flags__contains=["negative_cash"],
    ).exists()

    with pytest.raises(ValidationError):
        post_cash_transaction(
            business=business,
            tx_type=CashTransaction.TX_PAYMENT,
            effective_date=jalali_to_gregorian("1405/03/03"),
            amount_rial=50_000,
            financial_account=cash,
            party=vendor,
            actor=accountant_user,
        )

    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/03/04"),
        amount_rial=200_000,
        financial_account=cash,
        party=customer,
        actor=accountant_user,
    )
    assert get_financial_account_balance(cash) == 100_000

    # T-18 on separate block cash box: 08/01 +1M, 08/10 -800k, backdated 08/05 -300k -> rejected
    cash2 = create_financial_account(
        business=business,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق T-18",
        negative_balance_policy=FinancialAccount.NEG_BLOCK,
        actor=accountant_user,
    )
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/08/01"),
        amount_rial=1_000_000,
        financial_account=cash2,
        party=customer,
        actor=accountant_user,
    )
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=jalali_to_gregorian("1405/08/10"),
        amount_rial=800_000,
        financial_account=cash2,
        party=vendor,
        actor=accountant_user,
    )
    with pytest.raises(ValidationError) as exc_info:
        post_cash_transaction(
            business=business,
            tx_type=CashTransaction.TX_PAYMENT,
            effective_date=jalali_to_gregorian("1405/08/05"),
            amount_rial=300_000,
            financial_account=cash2,
            party=vendor,
            actor=accountant_user,
        )
    assert "۱۴۰۵/۰۸/۱۰" in str(exc_info.value)
    assert get_financial_account_balance(cash2) == 200_000
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True


@pytest.mark.django_db
def test_t14_invoice_reversal_blocked_by_active_allocation_and_receipt_reversal_guard(
    business, s5_env, accountant_user
):
    """T-14: Reversing invoice with active allocation blocked until released; receipt reversal respects block."""
    fy = s5_env["fy"]
    cash = s5_env["cash"]
    customer = s5_env["customer"]
    vendor = s5_env["vendor"]
    item = s5_env["item"]

    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/04/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=10_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )
    sale = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/04/02"),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=2_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    rcpt = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/04/03"),
        amount_rial=400_000,
        financial_account=cash,
        party=customer,
        actor=accountant_user,
    )
    alloc = allocate_amount(
        business=business,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=sale.id,
        amount_rial=400_000,
        actor=accountant_user,
    )

    # Reverse invoice blocked while allocation is active
    with pytest.raises(ValidationError):
        reverse_invoice(
            invoice=sale,
            effective_date=jalali_to_gregorian("1405/04/04"),
            reason="تلاش با تخصیص فعال",
            actor=accountant_user,
        )

    # Spend the cash so reversing receipt would cause negative balance -> blocked
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_EXPENSE_CASH,
        effective_date=jalali_to_gregorian("1405/04/04"),
        amount_rial=350_000,
        financial_account=cash,
        contra_account="6107",
        actor=accountant_user,
    )
    with pytest.raises(ValidationError):
        reverse_cash_transaction(
            tx=rcpt,
            effective_date=jalali_to_gregorian("1405/04/05"),
            reason="موجودی کافی نیست",
            actor=accountant_user,
        )

    # Release allocation -> now invoice reversal succeeds
    release_allocation(allocation=alloc, reason="آزادسازی برای معکوس", actor=accountant_user)
    reverse_invoice(
        invoice=sale,
        effective_date=jalali_to_gregorian("1405/04/05"),
        reason="اصلاح فاکتور",
        actor=accountant_user,
    )
    assert sale.status == Invoice.STATUS_REVERSED
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True


@pytest.mark.django_db
def test_p03_p11_p13_p23_p24_and_opening_balance_allocation(
    business, s5_env, manager_user, accountant_user
):
    """P-03 cash/POS sale, P-13 1103->1102, P-11, P-23 vendor refund cap, P-24, and OpeningPartyBalance alloc."""
    fy = s5_env["fy"]
    cash = s5_env["cash"]
    bank = s5_env["bank"]
    customer = s5_env["customer"]
    vendor = s5_env["vendor"]
    item = s5_env["item"]

    # Opening balance: Vendor credit 500,000 (2101), Customer debit 300,000 (1104), Cash 1,000,000, Item 10x100k
    post_opening_balance(
        business=business,
        effective_date=jalali_to_gregorian("1405/01/02"),
        lines=[
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_CASH_BANK,
                financial_account=cash,
                direction="debit",
                amount_rial=1_000_000,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_PARTY,
                party=customer,
                party_account_code="1104",
                direction="debit",
                amount_rial=300_000,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_PARTY,
                party=vendor,
                party_account_code="2101",
                direction="credit",
                amount_rial=500_000,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY,
                item=item,
                qty_milli=10_000,
                direction="debit",
                amount_rial=1_000_000,
            ),
        ],
        actor=manager_user,
    )

    # Allocate payment to OpeningPartyBalance (2101)
    opb_vendor = OpeningPartyBalance.objects.get(business=business, party=vendor)
    pay = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=jalali_to_gregorian("1405/05/01"),
        amount_rial=700_000,  # 500k settles opening + 200k vendor advance
        financial_account=cash,
        party=vendor,
        actor=accountant_user,
    )
    fifo = suggest_fifo_allocations(
        business=business, party=vendor, side="vendor", available_amount=700_000
    )
    assert len(fifo) == 1 and fifo[0]["suggested_amount"] == 500_000
    allocate_amount(
        business=business,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=pay.id,
        target_type=Allocation.TARGET_OPENING_BALANCE,
        target_id=opb_vendor.id,
        amount_rial=500_000,
        actor=accountant_user,
    )
    assert get_opening_balance_open_amount(opb_vendor) == 0

    # P-23 Vendor Refund cap: max 200,000; 250,000 rejected
    with pytest.raises(ValidationError):
        post_cash_transaction(
            business=business,
            tx_type=CashTransaction.TX_VENDOR_REFUND,
            effective_date=jalali_to_gregorian("1405/05/02"),
            amount_rial=250_000,
            financial_account=cash,
            party=vendor,
            actor=accountant_user,
        )
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_VENDOR_REFUND,
        effective_date=jalali_to_gregorian("1405/05/02"),
        amount_rial=200_000,
        financial_account=cash,
        party=vendor,
        actor=accountant_user,
    )

    # P-03 Cash/POS Sale routed via 1103 in_transit then P-13 settled to 1102
    business.pos_settlement_account_code = Business.POS_IN_TRANSIT
    business.save(update_fields=["pos_settlement_account_code"])

    inv_p03, rcpt_p03, alloc_p03 = post_cash_sale_invoice(
        business=business,
        effective_date=jalali_to_gregorian("1405/05/05"),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=2_000, unit_price_rial=250_000)],
        financial_account=bank,
        method=CashTransaction.METHOD_POS,
        actor=accountant_user,
    )
    assert inv_p03.net_total_rial == 500_000
    assert rcpt_p03.amount_rial == 500_000
    assert alloc_p03.amount_rial == 500_000
    assert get_invoice_open_balance(inv_p03)["open_balance"] == 0
    assert get_financial_account_balance(bank, bucket=CashMovement.BUCKET_IN_TRANSIT) == 500_000
    assert get_financial_account_balance(bank, bucket=CashMovement.BUCKET_SETTLED) == 0

    # P-13 POS settlement (1103 -> 1102)
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_POS_SETTLEMENT,
        effective_date=jalali_to_gregorian("1405/05/06"),
        amount_rial=500_000,
        financial_account=bank,
        actor=accountant_user,
    )
    assert get_financial_account_balance(bank, bucket=CashMovement.BUCKET_IN_TRANSIT) == 0
    assert get_financial_account_balance(bank, bucket=CashMovement.BUCKET_SETTLED) == 500_000

    # P-11 Accrued expense (with vendor & without party)
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
        effective_date=jalali_to_gregorian("1405/05/07"),
        amount_rial=100_000,
        party=vendor,
        contra_account="6103",
        actor=accountant_user,
    )
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
        effective_date=jalali_to_gregorian("1405/05/07"),
        amount_rial=80_000,
        contra_account="6107",
        actor=accountant_user,
    )

    # P-24 Free Cash Entry: Loan inflow (2105) + Fixed Asset outflow (1201); reject control accounts
    with pytest.raises(ValidationError):
        post_cash_transaction(
            business=business,
            tx_type=CashTransaction.TX_FREE_CASH_ENTRY,
            effective_date=jalali_to_gregorian("1405/05/08"),
            amount_rial=100_000,
            free_direction=CashTransaction.FREE_IN,
            financial_account=bank,
            contra_account="1104",
            actor=accountant_user,
        )
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_FREE_CASH_ENTRY,
        effective_date=jalali_to_gregorian("1405/05/08"),
        amount_rial=1_000_000,
        free_direction=CashTransaction.FREE_IN,
        financial_account=bank,
        contra_account="2105",
        actor=accountant_user,
    )
    post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_FREE_CASH_ENTRY,
        effective_date=jalali_to_gregorian("1405/05/09"),
        amount_rial=300_000,
        free_direction=CashTransaction.FREE_OUT,
        financial_account=bank,
        contra_account="1201",
        actor=accountant_user,
    )
    assert get_financial_account_balance(bank, bucket=CashMovement.BUCKET_SETTLED) == 1_200_000

    # Reconciliation = 0 across ALL 6 control accounts
    recon = control_reconciliation_report(fiscal_year=fy)
    assert recon["all_reconciled"] is True
    for it in recon["items"]:
        assert it.diff == 0


@pytest.mark.django_db(transaction=True)
def test_t24_concurrent_cash_payment_under_block():
    """T-24 cash concurrency: cash 500k under block, 2 threads paying 400k -> strictly 1 succeeds, balance 100k."""
    roles = Role.ensure_defaults()
    biz = Business.objects.create(name="همزمانی صندوق", code="concurrent-cash")
    mgr = User.objects.create_user(username="cmgr5", password="StrongPass123!")
    acc = User.objects.create_user(username="cacc5", password="StrongPass123!")
    BusinessMembership.objects.create(business=biz, user=mgr, role=roles[ROLE_MANAGER], is_active=True)
    BusinessMembership.objects.create(business=biz, user=acc, role=roles[ROLE_ACCOUNTANT], is_active=True)

    seed_default_coa(biz, mgr)
    create_fiscal_year(
        business=biz,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=mgr,
    )
    cash = create_financial_account(
        business=biz,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق همزمانی",
        negative_balance_policy=FinancialAccount.NEG_BLOCK,
        actor=acc,
    )
    vendor = create_party(
        business=biz, name="فروشنده همزمانی", is_customer=False, is_vendor=True, actor=acc
    )
    post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_OWNER_CONTRIBUTION,
        effective_date=jalali_to_gregorian("1405/09/01"),
        amount_rial=500_000,
        financial_account=cash,
        actor=mgr,
    )

    def pay_400k(_):
        try:
            post_cash_transaction(
                business=biz,
                tx_type=CashTransaction.TX_PAYMENT,
                effective_date=jalali_to_gregorian("1405/09/02"),
                amount_rial=400_000,
                financial_account=cash,
                party=vendor,
                actor=acc,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay_400k, [1, 2]))

    assert sorted(results) == ["ok", "rejected"]
    assert get_financial_account_balance(cash) == 100_000


@pytest.mark.django_db
def test_stage5_rtl_ui_views(client, business, s5_env, manager_user, accountant_user):
    cash = s5_env["cash"]
    customer = s5_env["customer"]
    tx = post_cash_transaction(
        business=business,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/06/01"),
        amount_rial=250_000,
        financial_account=cash,
        party=customer,
        actor=accountant_user,
    )

    client.force_login(manager_user)
    for url in (
        reverse("treasury:tx_list"),
        reverse("treasury:tx_detail", args=[tx.id]),
        reverse("treasury:account_turnover", args=[cash.id]),
    ):
        resp = client.get(url)
        assert resp.status_code == 200
        assert 'dir="rtl"' in resp.content.decode("utf-8")
    # Phase 5c: the old quick cash sale page now opens the invoice form in cash mode.
    resp = client.get(reverse("treasury:cash_sale"))
    assert resp.status_code == 302 and resp["Location"].endswith("?type=sales&mode=cash")

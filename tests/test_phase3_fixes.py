"""Phase 3 TDD Red/Green Tests for Fix-10 through Fix-15."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import pytest
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connections
from django.test.utils import CaptureQueriesContext

from apps.commerce.models import Invoice, InvoiceLine, OpeningPartyBalance
from apps.commerce.services import (
    InvoiceLineInput,
    create_party,
    post_invoice,
    reverse_invoice,
)
from apps.core.models import Business, DocumentCounter
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockBalance
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.models import FiscalYear, JournalLine
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.closing import close_fiscal_year
from apps.reporting.integrity import check_integrity
from apps.treasury.allocations import allocate_amount
from apps.treasury.models import (
    Allocation,
    CashMovement,
    CashTransaction,
    FinancialAccount,
    OpeningBatch,
)
from apps.treasury.services import (
    OpeningLineInput,
    check_cash_outflow_balance,
    create_financial_account,
    post_cash_sale_invoice,
    post_cash_transaction,
    post_opening_balance,
)


def _setup_p3_biz(code: str, mgr, acc):
    from apps.core.models import BusinessMembership, Role
    from apps.core.permissions import ROLE_ACCOUNTANT, ROLE_MANAGER

    roles = Role.ensure_defaults()
    biz = Business.objects.create(name=f"کسب‌وکار {code}", code=code)
    BusinessMembership.objects.create(business=biz, user=mgr, role=roles[ROLE_MANAGER], is_active=True)
    BusinessMembership.objects.create(business=biz, user=acc, role=roles[ROLE_ACCOUNTANT], is_active=True)
    seed_default_coa(biz, mgr)
    fy = create_fiscal_year(
        business=biz,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=mgr,
    )
    wh = ensure_default_warehouse(biz)
    cash1 = create_financial_account(
        business=biz,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق ۱",
        negative_balance_policy=FinancialAccount.NEG_BLOCK,
        actor=mgr,
    )
    cash2 = create_financial_account(
        business=biz,
        account_type=FinancialAccount.TYPE_CASH,
        name="صندوق ۲",
        negative_balance_policy=FinancialAccount.NEG_BLOCK,
        actor=mgr,
    )
    cust = create_party(business=biz, name="مشتری", is_customer=True, actor=acc)
    vendor = create_party(business=biz, name="فروشنده", is_customer=False, is_vendor=True, actor=acc)
    goods = create_item(
        business=biz,
        item_type=Item.TYPE_GOODS,
        code="P3-01",
        name="کالای فاز۳",
        actor=acc,
    )
    post_opening_balance(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/01"),
        lines=[
            OpeningLineInput(line_kind="cash_bank", financial_account=cash1, amount_rial=50_000_000),
            OpeningLineInput(line_kind="cash_bank", financial_account=cash2, amount_rial=50_000_000),
            OpeningLineInput(line_kind="inventory", item=goods, warehouse=wh, qty_milli=500_000, amount_rial=50_000_000),
        ],
        actor=mgr,
    )
    return {
        "business": biz,
        "fy": fy,
        "wh": wh,
        "cash1": cash1,
        "cash2": cash2,
        "customer": cust,
        "vendor": vendor,
        "goods": goods,
    }


@pytest.mark.django_db(transaction=True)
def test_fix10_no_deadlock_cash_sale_vs_payment(manager_user, accountant_user):
    """Fix-10: 30 iterations of concurrent cash sale + payment on same FinancialAccount -> 0 deadlocks."""
    env = _setup_p3_biz("p3-fix10", manager_user, accountant_user)
    biz = env["business"]
    cash1 = env["cash1"]
    cust = env["customer"]
    vendor = env["vendor"]
    goods = env["goods"]

    for i in range(30):
        def do_sale(_):
            try:
                post_cash_sale_invoice(
                    business=biz,
                    effective_date=jalali_to_gregorian("1405/02/01"),
                    party=cust,
                    lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=150_000)],
                    financial_account=cash1,
                    actor=accountant_user,
                )
                return "ok"
            finally:
                connections.close_all()

        def do_payment(_):
            try:
                post_cash_transaction(
                    business=biz,
                    tx_type=CashTransaction.TX_PAYMENT,
                    effective_date=jalali_to_gregorian("1405/02/01"),
                    amount_rial=50_000,
                    financial_account=cash1,
                    party=vendor,
                    actor=accountant_user,
                )
                return "ok"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(do_sale, i)
            f2 = pool.submit(do_payment, i)
            assert f1.result() == "ok"
            assert f2.result() == "ok"

    assert check_integrity(biz) == []


@pytest.mark.django_db(transaction=True)
def test_fix11_concurrent_returns_same_line(manager_user, accountant_user):
    """Fix-11: Two concurrent 3-unit returns from a 5-unit invoice -> strictly 1 succeeds."""
    env = _setup_p3_biz("p3-fix11-ret", manager_user, accountant_user)
    biz = env["business"]
    cust = env["customer"]
    goods = env["goods"]

    sale = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/02/01"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=5_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    ref_line = sale.lines.first()

    def do_ret(_):
        try:
            post_invoice(
                business=biz,
                invoice_type=Invoice.TYPE_SALES_RETURN,
                effective_date=jalali_to_gregorian("1405/02/02"),
                party=cust,
                reference_invoice=sale,
                lines=[InvoiceLineInput(reference_line=ref_line, qty_milli=3_000)],
                actor=accountant_user,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(do_ret, [1, 2]))
    assert sorted(results) == ["ok", "rejected"]
    assert check_integrity(biz) == []


@pytest.mark.django_db(transaction=True)
def test_fix11_concurrent_refunds_different_cash_accounts(manager_user, accountant_user):
    """Fix-11: 100k credit, two concurrent 100k refunds from cash1 & cash2 -> strictly 1 succeeds."""
    env = _setup_p3_biz("p3-fix11-ref", manager_user, accountant_user)
    biz = env["business"]
    cash1 = env["cash1"]
    cash2 = env["cash2"]
    cust = env["customer"]

    post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/02/01"),
        amount_rial=100_000,
        financial_account=cash1,
        party=cust,
        actor=accountant_user,
    )

    def do_refund(fa):
        try:
            post_cash_transaction(
                business=biz,
                tx_type=CashTransaction.TX_CUSTOMER_REFUND,
                effective_date=jalali_to_gregorian("1405/02/02"),
                amount_rial=100_000,
                financial_account=fa,
                party=cust,
                actor=accountant_user,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(do_refund, [cash1, cash2]))
    assert sorted(results) == ["ok", "rejected"]
    assert check_integrity(biz) == []


@pytest.mark.django_db(transaction=True)
def test_fix11_concurrent_refund_and_manual_allocation(manager_user, accountant_user):
    """Fix-09b/11: 100k unallocated receipt, concurrent 100k refund and 100k manual allocation -> strictly 1 succeeds."""
    env = _setup_p3_biz("p3-fix11-alloc", manager_user, accountant_user)
    biz = env["business"]
    cash1 = env["cash1"]
    cust = env["customer"]
    goods = env["goods"]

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
        financial_account=cash1,
        party=cust,
        actor=accountant_user,
    )

    def do_refund():
        try:
            post_cash_transaction(
                business=biz,
                tx_type=CashTransaction.TX_CUSTOMER_REFUND,
                effective_date=jalali_to_gregorian("1405/02/02"),
                amount_rial=100_000,
                financial_account=cash1,
                party=cust,
                actor=accountant_user,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    def do_alloc():
        try:
            allocate_amount(
                business=biz,
                source_type=Allocation.SOURCE_CASH_TX,
                source_id=rcpt.id,
                target_type=Allocation.TARGET_INVOICE,
                target_id=inv.id,
                amount_rial=100_000,
                actor=accountant_user,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_refund)
        f2 = pool.submit(do_alloc)
        results = sorted([f1.result(), f2.result()])
    assert results == ["ok", "rejected"]
    assert check_integrity(biz) == []


@pytest.mark.django_db(transaction=True)
def test_fix11_concurrent_return_and_reverse_invoice(manager_user, accountant_user):
    """Fix-11: Concurrent sales return and reverse of the same invoice -> strictly 1 succeeds."""
    env = _setup_p3_biz("p3-fix11-rev", manager_user, accountant_user)
    biz = env["business"]
    cust = env["customer"]
    goods = env["goods"]

    sale = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/02/01"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=2_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    ref_line = sale.lines.first()

    def do_return():
        try:
            post_invoice(
                business=biz,
                invoice_type=Invoice.TYPE_SALES_RETURN,
                effective_date=jalali_to_gregorian("1405/02/02"),
                party=cust,
                reference_invoice=sale,
                lines=[InvoiceLineInput(reference_line=ref_line, qty_milli=1_000)],
                actor=accountant_user,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    def do_reverse():
        try:
            reverse_invoice(
                invoice=sale,
                effective_date=jalali_to_gregorian("1405/02/02"),
                reason="معکوس همزمان",
                actor=accountant_user,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_return)
        f2 = pool.submit(do_reverse)
        results = sorted([f1.result(), f2.result()])
    assert results == ["ok", "rejected"]
    assert check_integrity(biz) == []


@pytest.mark.django_db(transaction=True)
def test_fix12_atomic_close_fiscal_year_vs_concurrent_post(manager_user, accountant_user):
    """Fix-12: Concurrent invoice on last day of FY and close_fiscal_year -> never closed FY with non-zero 4..6."""
    env = _setup_p3_biz("p3-fix12", manager_user, accountant_user)
    biz = env["business"]
    fy = env["fy"]
    cust = env["customer"]
    goods = env["goods"]
    next_fy = create_fiscal_year(
        business=biz,
        name="۱۴۰۶",
        start_date=jalali_to_gregorian("1406/01/01"),
        end_date=jalali_to_gregorian("1406/12/29"),
        actor=manager_user,
    )

    def do_post():
        try:
            post_invoice(
                business=biz,
                invoice_type=Invoice.TYPE_SALES,
                effective_date=jalali_to_gregorian("1405/12/29"),
                party=cust,
                lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=200_000)],
                actor=accountant_user,
            )
            return "posted"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    def do_close():
        try:
            close_fiscal_year(
                business=biz,
                fiscal_year=fy,
                next_fiscal_year=next_fy,
                actor=manager_user,
            )
            return "closed"
        except ValidationError:
            return "close_rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_post)
        f2 = pool.submit(do_close)
        r_post = f1.result()
        r_close = f2.result()

    fy.refresh_from_db()
    if fy.status == FiscalYear.STATUS_CLOSED:
        # Sum of groups 4..6 in closed FY MUST be strictly zero
        for prefix in ("4", "5", "6"):
            net = sum(
                (l.debit - l.credit)
                for l in JournalLine.objects.filter(
                    journal_entry__business=biz,
                    journal_entry__fiscal_year=fy,
                    journal_entry__status="posted",
                    account__code__startswith=prefix,
                )
            )
            assert net == 0
    assert check_integrity(biz) == []


@pytest.mark.django_db(transaction=True)
def test_fix13_concurrent_idempotency_no_500(manager_user, accountant_user):
    """Fix-13: Two concurrent calls with same idempotency_key & payload -> 1 doc created, both return same doc."""
    env = _setup_p3_biz("p3-fix13", manager_user, accountant_user)
    biz = env["business"]
    cust = env["customer"]
    goods = env["goods"]

    def do_post(_):
        try:
            inv = post_invoice(
                business=biz,
                invoice_type=Invoice.TYPE_SALES,
                effective_date=jalali_to_gregorian("1405/02/01"),
                party=cust,
                lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=150_000)],
                idempotency_key="concurrent-idem-key-1",
                actor=accountant_user,
            )
            return inv.id
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(do_post, [1, 2]))
    assert ids[0] == ids[1]
    assert Invoice.objects.filter(business=biz, invoice_type=Invoice.TYPE_SALES).count() == 1
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix14_admin_readonly_and_trigger_blocks_migrating_guc(manager_user, accountant_user):
    """Fix-14: Critical models read-only in admin; SQL UPDATE on posted Invoice fails even with hesabb.migrating=on."""
    for model_cls in (
        Invoice,
        InvoiceLine,
        StockBalance,
        CashTransaction,
        Allocation,
        DocumentCounter,
        FiscalYear,
        Business,
        OpeningBatch,
        OpeningPartyBalance,
    ):
        ma = admin.site._registry.get(model_cls)
        if ma is not None:
            # Must disallow add/change/delete on read-only financial models
            class _Req:
                user = manager_user
            assert ma.has_change_permission(_Req()) is False
            assert ma.has_delete_permission(_Req()) is False

    env = _setup_p3_biz("p3-fix14", manager_user, accountant_user)
    biz = env["business"]
    cust = env["customer"]
    goods = env["goods"]
    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/02/01"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=150_000)],
        actor=accountant_user,
    )

    from django.db import connection, transaction

    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    "UPDATE commerce_invoice SET net_total_rial = 1 WHERE id = %s",
                    [inv.id],
                )

    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SET LOCAL hesabb.migrating = 'on'")
                cur.execute(
                    "UPDATE commerce_invoice SET net_total_rial = 1 WHERE id = %s",
                    [inv.id],
                )


@pytest.mark.django_db
@pytest.mark.skip_integrity
def test_fix15_cash_outflow_balance_query_count(manager_user, accountant_user):
    """Fix-15: check_cash_outflow_balance with 5,000 movements executes <= 5 SQL queries."""
    from django.db import connection
    import datetime

    env = _setup_p3_biz("p3-fix15", manager_user, accountant_user)
    biz = env["business"]
    cash1 = env["cash1"]

    # Bulk create 5,000 CashMovements (skip_integrity? No, we can check before or clean? Wait: bulk_create without GL violates Inv-3!
    # So mark or just test query count and clean? No, check_integrity runs in teardown!
    # Wait: let's post 1 opening_batch + or test with @pytest.mark.skip_integrity? Better: use a separate test or skip_integrity!)
    base_date = jalali_to_gregorian("1405/01/02")
    mvs = [
        CashMovement(
            business=biz,
            financial_account=cash1,
            bucket=CashMovement.BUCKET_SETTLED,
            effective_date=base_date + datetime.timedelta(days=i % 300),
            direction=CashMovement.DIR_IN,
            amount_rial=1_000,
            method=CashMovement.METHOD_CASH,
            source_type="cash_tx",
            source_id=900000 + i,
            source_line_id=1,
        )
        for i in range(5_000)
    ]
    CashMovement.objects.bulk_create(mvs)

    with CaptureQueriesContext(connection) as ctx:
        res = check_cash_outflow_balance(
            financial_account=cash1,
            bucket=CashMovement.BUCKET_SETTLED,
            effective_date=base_date + datetime.timedelta(days=150),
            outbound_amount=100_000,
        )
    assert len(ctx) <= 5
    assert res["would_go_negative"] is False


@pytest.mark.django_db(transaction=True)
def test_fix10b_1_concurrent_reverse_receipt_and_refund(manager_user, accountant_user):
    """Fix-10b.1: 100k unallocated receipt, concurrent reverse_cash_transaction & 100k refund -> strictly 1 succeeds."""
    from apps.treasury.services import reverse_cash_transaction

    env = _setup_p3_biz("p3-fix10b-1", manager_user, accountant_user)
    biz = env["business"]
    cash1 = env["cash1"]
    cust = env["customer"]

    rcpt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/02/01"),
        amount_rial=100_000,
        financial_account=cash1,
        party=cust,
        actor=accountant_user,
    )

    def do_reverse():
        try:
            reverse_cash_transaction(
                tx=rcpt,
                effective_date=jalali_to_gregorian("1405/02/02"),
                reason="معکوس همزمان",
                actor=accountant_user,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    def do_refund():
        try:
            post_cash_transaction(
                business=biz,
                tx_type=CashTransaction.TX_CUSTOMER_REFUND,
                effective_date=jalali_to_gregorian("1405/02/02"),
                amount_rial=100_000,
                financial_account=cash1,
                party=cust,
                actor=accountant_user,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_reverse)
        f2 = pool.submit(do_refund)
        results = sorted([f1.result(), f2.result()])
    assert results == ["ok", "rejected"]
    assert check_integrity(biz) == []


@pytest.mark.django_db(transaction=True)
def test_fix10b_2_concurrent_reverse_receipt_and_close_fy(manager_user, accountant_user):
    """Fix-10b.2: Concurrent reverse_cash_transaction on last day of FY & close_fiscal_year."""
    from apps.treasury.services import reverse_cash_transaction

    env = _setup_p3_biz("p3-fix10b-2", manager_user, accountant_user)
    biz = env["business"]
    fy = env["fy"]
    cash1 = env["cash1"]
    cust = env["customer"]
    next_fy = create_fiscal_year(
        business=biz,
        name="۱۴۰۶",
        start_date=jalali_to_gregorian("1406/01/01"),
        end_date=jalali_to_gregorian("1406/12/29"),
        actor=manager_user,
    )
    rcpt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=jalali_to_gregorian("1405/12/29"),
        amount_rial=100_000,
        financial_account=cash1,
        party=cust,
        actor=accountant_user,
    )

    def do_reverse():
        try:
            reverse_cash_transaction(
                tx=rcpt,
                effective_date=jalali_to_gregorian("1405/12/29"),
                reason="معکوس روز آخر",
                actor=accountant_user,
            )
            return "reversed"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    def do_close():
        try:
            close_fiscal_year(
                business=biz,
                fiscal_year=fy,
                next_fiscal_year=next_fy,
                actor=manager_user,
            )
            return "closed"
        except ValidationError:
            return "close_rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_reverse)
        f2 = pool.submit(do_close)
        f1.result()
        f2.result()

    assert check_integrity(biz) == []


@pytest.mark.django_db(transaction=True)
def test_fix10b_3_no_deadlock_release_allocate_reverse_30_iters(manager_user, accountant_user):
    """Fix-10b.3: 30 iterations of concurrent release_allocation, allocate_amount, reverse_cash_transaction -> 0 deadlocks."""
    from apps.treasury.allocations import release_allocation
    from apps.treasury.services import reverse_cash_transaction

    env = _setup_p3_biz("p3-fix10b-3", manager_user, accountant_user)
    biz = env["business"]
    cash1 = env["cash1"]
    cust = env["customer"]
    goods = env["goods"]

    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/02/01"),
        party=cust,
        lines=[InvoiceLineInput(item=goods, qty_milli=30_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )

    for i in range(30):
        rcpt1 = post_cash_transaction(
            business=biz,
            tx_type=CashTransaction.TX_RECEIPT,
            effective_date=jalali_to_gregorian("1405/02/02"),
            amount_rial=50_000,
            financial_account=cash1,
            party=cust,
            actor=accountant_user,
        )
        rcpt2 = post_cash_transaction(
            business=biz,
            tx_type=CashTransaction.TX_RECEIPT,
            effective_date=jalali_to_gregorian("1405/02/02"),
            amount_rial=50_000,
            financial_account=cash1,
            party=cust,
            actor=accountant_user,
        )
        alloc1 = allocate_amount(
            business=biz,
            source_type=Allocation.SOURCE_CASH_TX,
            source_id=rcpt1.id,
            target_type=Allocation.TARGET_INVOICE,
            target_id=inv.id,
            amount_rial=50_000,
            actor=accountant_user,
        )

        def do_release():
            try:
                release_allocation(allocation=alloc1, reason="تست همزمانی", actor=accountant_user)
            except ValidationError:
                pass
            finally:
                connections.close_all()

        def do_alloc():
            try:
                allocate_amount(
                    business=biz,
                    source_type=Allocation.SOURCE_CASH_TX,
                    source_id=rcpt2.id,
                    target_type=Allocation.TARGET_INVOICE,
                    target_id=inv.id,
                    amount_rial=50_000,
                    actor=accountant_user,
                )
            except ValidationError:
                pass
            finally:
                connections.close_all()

        def do_rev():
            try:
                reverse_cash_transaction(
                    tx=rcpt1,
                    effective_date=jalali_to_gregorian("1405/02/03"),
                    reason="معکوس همزمان",
                    actor=accountant_user,
                )
            except ValidationError:
                pass
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as pool:
            f1 = pool.submit(do_release)
            f2 = pool.submit(do_alloc)
            f3 = pool.submit(do_rev)
            f1.result()
            f2.result()
            f3.result()

    assert check_integrity(biz) == []


def test_fix10b_4_structural_all_posting_functions_use_acquire_posting_locks():
    """Fix-10b.4: AST structural check that every public post_*/reverse_*/allocate_amount/release_allocation calls acquire_posting_locks."""
    import ast
    from pathlib import Path
    from django.conf import settings

    # Explicit allowlist with documented architectural reasons
    ALLOWLIST = {
        ("apps/ledger/services.py", "post_journal_entry"): "Low-level ledger primitive invoked inside domain services that already hold acquire_posting_locks",
        ("apps/ledger/services.py", "reverse_journal_entry"): "Low-level ledger primitive invoked inside domain services that already hold acquire_posting_locks",
        ("apps/ledger/services.py", "post_closing_entry_p19"): "Closing primitive invoked inside close_fiscal_year under Business/FiscalYear FOR UPDATE",
        ("apps/ledger/services.py", "post_opening_carryforward_entry_p20"): "Closing primitive invoked inside close_fiscal_year under Business/FiscalYear FOR UPDATE",
        ("apps/inventory/services.py", "reverse_stock_movements_for_source"): "Internal stock reversal helper invoked inside reverse_invoice / reverse_opening_balance under acquire_posting_locks",
    }

    target_names = {"allocate_amount", "release_allocation"}
    base = Path(settings.BASE_DIR)
    files = sorted((base / "apps").glob("*/services.py")) + [
        base / "apps" / "treasury" / "allocations.py"
    ]

    missing: list[str] = []
    for fpath in files:
        rel = str(fpath.relative_to(base))
        tree = ast.parse(fpath.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                fn = node.name
                if fn.startswith("post_") or fn.startswith("reverse_") or fn in target_names:
                    if (rel, fn) in ALLOWLIST:
                        continue
                    called = any(
                        isinstance(sub, ast.Call)
                        and (
                            (isinstance(sub.func, ast.Name) and sub.func.id == "acquire_posting_locks")
                            or (isinstance(sub.func, ast.Attribute) and sub.func.attr == "acquire_posting_locks")
                        )
                        for sub in ast.walk(node)
                    )
                    if not called:
                        missing.append(f"{rel}:{fn}")

    assert missing == [], f"Functions missing acquire_posting_locks: {missing}"

"""Phase 1 TDD Red/Green Tests for Fix-01 through Fix-06."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.urls import reverse

from apps.commerce.models import Invoice
from apps.commerce.services import (
    InvoiceLineInput,
    create_party,
    post_invoice,
    reverse_invoice,
)
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockBalance, StockCount, StockMovement
from apps.inventory.services import (
    StockCountLineInput,
    create_item,
    ensure_default_warehouse,
    ensure_stock_balance_row,
    post_stock_count,
    record_inbound_stock,
    update_item_negative_policy,
)
from apps.ledger.models import JournalEntry, JournalLine
from apps.ledger.services import create_fiscal_year, reverse_journal_entry, seed_default_coa
from apps.reporting.integrity import check_integrity
from apps.treasury.models import OpeningBatchLine
from apps.treasury.services import OpeningLineInput, post_opening_balance


@pytest.fixture
def p1_env(db, business, manager_user, accountant_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    wh = ensure_default_warehouse(business)
    customer = create_party(
        business=business,
        name="مشتری فاز۱",
        is_customer=True,
        is_vendor=False,
        actor=accountant_user,
    )
    vendor = create_party(
        business=business,
        name="فروشنده فاز۱",
        is_customer=False,
        is_vendor=True,
        actor=accountant_user,
    )
    goods = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="P1-01",
        name="کالای تست فاز۱",
        default_sale_price=200_000,
        negative_stock_policy=Item.NEG_ALLOW,
        actor=accountant_user,
    )
    return {
        "business": business,
        "fy": fy,
        "wh": wh,
        "customer": customer,
        "vendor": vendor,
        "goods": goods,
        "manager": manager_user,
        "accountant": accountant_user,
    }


def _seed_last_purchase_price(biz, wh, goods, vendor, acc_user, price=100_000):
    """Buy 1 unit at price and sell 1 unit at price so qty=0, last_purchase_unit_cost=price."""
    d0 = jalali_to_gregorian("1405/01/02")
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=d0,
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=price)],
        actor=acc_user,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=d0,
        party=create_party(
            business=biz, name="مشتری اولیه", is_customer=True, is_vendor=False, actor=acc_user
        ),
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=price)],
        actor=acc_user,
    )


@pytest.mark.django_db
def test_fix01_domain_reversal_from_ledger_blocked(client, p1_env):
    biz = p1_env["business"]
    acc = p1_env["accountant"]
    goods = p1_env["goods"]
    customer = p1_env["customer"]

    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=1_000_000)],
        confirm_warnings=True,
        actor=acc,
    )

    # Direct reverse_journal_entry without _domain_call=True must fail
    with pytest.raises(ValidationError):
        reverse_journal_entry(
            entry=inv.journal_entry,
            effective_date=jalali_to_gregorian("1405/01/11"),
            reason="تلاش مستقیم",
            actor=acc,
        )

    # POST to ledger:entry_reverse must be rejected; invoice stays posted
    client.force_login(acc)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    client.post(
        reverse("ledger:entry_reverse", args=[inv.journal_entry_id]),
        data={"effective_date_jalali": "1405/01/11", "reason": "تلاش از دفترکل"},
    )
    inv.refresh_from_db()
    inv.journal_entry.refresh_from_db()
    assert inv.status == Invoice.STATUS_POSTED
    assert inv.journal_entry.status == JournalEntry.STATUS_POSTED
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix02_a_and_b_reverse_purchase_guard_and_mirror(p1_env):
    biz = p1_env["business"]
    wh = p1_env["wh"]
    goods = p1_env["goods"]
    vendor = p1_env["vendor"]
    customer = p1_env["customer"]
    acc = p1_env["accountant"]

    _seed_last_purchase_price(biz, wh, goods, vendor, acc, price=100_000)

    # Sell 4 units provisionally (400,000)
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, unit_price_rial=200_000)],
        confirm_warnings=True,
        actor=acc,
    )
    # Buy 10 x 120,000 (triggers P-17 = 80,000), then buy 4 x 120,000
    p1 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/11"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=120_000)],
        actor=acc,
    )
    p2 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/12"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, unit_price_rial=120_000)],
        actor=acc,
    )

    # (A) Reversing first purchase must be rejected because p2 followed it
    with pytest.raises(ValidationError):
        reverse_invoice(
            invoice=p1,
            effective_date=jalali_to_gregorian("1405/01/13"),
            reason="تلاش معکوس خرید اول",
            actor=acc,
        )

    # (B) Reversing second purchase is allowed -> stock = 6 units, 720,000 Rials; 1106 = 720,000
    reverse_invoice(
        invoice=p2,
        effective_date=jalali_to_gregorian("1405/01/13"),
        reason="معکوس خرید دوم",
        actor=acc,
    )
    bal = StockBalance.objects.get(business=biz, item=goods, warehouse=wh)
    assert bal.qty_milli == 6_000
    assert bal.value_rial == 720_000
    agg_1106 = JournalLine.objects.filter(
        journal_entry__business=biz,
        journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
        account__code="1106",
        dimension_id=goods.id,
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    assert int(agg_1106["d"] or 0) - int(agg_1106["c"] or 0) == 720_000


@pytest.mark.django_db
def test_fix02_c_reverse_purchase_return_mirrors_return_diff(p1_env):
    biz = p1_env["business"]
    wh = p1_env["wh"]
    goods = p1_env["goods"]
    vendor = p1_env["vendor"]
    customer = p1_env["customer"]
    acc = p1_env["accountant"]

    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=100_000)],
        actor=acc,
    )
    p2 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/06"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=200_000)],
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/07"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=15_000, unit_price_rial=300_000)],
        actor=acc,
    )
    pr = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE_RETURN,
        effective_date=jalali_to_gregorian("1405/01/08"),
        party=vendor,
        reference_invoice=p2,
        lines=[InvoiceLineInput(item=goods, qty_milli=5_000, reference_line=p2.lines.first())],
        actor=acc,
    )
    bal = StockBalance.objects.get(business=biz, item=goods, warehouse=wh)
    assert bal.qty_milli == 0 and bal.value_rial == 0

    reverse_invoice(
        invoice=pr,
        effective_date=jalali_to_gregorian("1405/01/09"),
        reason="معکوس برگشت خرید",
        actor=acc,
    )
    bal.refresh_from_db()
    assert bal.qty_milli == 5_000
    assert bal.value_rial == 750_000
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix02_d_sale_after_p17_reverse_blocked_return_allowed(p1_env):
    biz = p1_env["business"]
    wh = p1_env["wh"]
    goods = p1_env["goods"]
    vendor = p1_env["vendor"]
    customer = p1_env["customer"]
    acc = p1_env["accountant"]

    _seed_last_purchase_price(biz, wh, goods, vendor, acc, price=100_000)

    sale = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, unit_price_rial=200_000)],
        confirm_warnings=True,
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/11"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=120_000)],
        actor=acc,
    )

    with pytest.raises(ValidationError):
        reverse_invoice(
            invoice=sale,
            effective_date=jalali_to_gregorian("1405/01/12"),
            reason="تلاش معکوس فروش",
            actor=acc,
        )

    sr = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=jalali_to_gregorian("1405/01/12"),
        party=customer,
        reference_invoice=sale,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, reference_line=sale.lines.first())],
        actor=acc,
    )
    assert sr.total_cost_rial == 480_000
    bal = StockBalance.objects.get(business=biz, item=goods, warehouse=wh)
    assert bal.qty_milli == 10_000
    assert bal.value_rial == 1_200_000
    agg_5101 = JournalLine.objects.filter(
        journal_entry__business=biz,
        journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
        account__code="5101",
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    # Initial seed sale had 100k cost, then sale+P17=480k, sales return=-480k => net 5101 == 100,000 (seed only)
    assert int(agg_5101["d"] or 0) - int(agg_5101["c"] or 0) == 100_000


@pytest.mark.django_db
def test_fix03_moving_average_after_purchase_return(p1_env):
    biz = p1_env["business"]
    wh = p1_env["wh"]
    goods = p1_env["goods"]
    vendor = p1_env["vendor"]
    customer = p1_env["customer"]
    acc = p1_env["accountant"]

    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=100_000)],
        actor=acc,
    )
    p2 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/06"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=200_000)],
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE_RETURN,
        effective_date=jalali_to_gregorian("1405/01/07"),
        party=vendor,
        reference_invoice=p2,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, reference_line=p2.lines.first())],
        actor=acc,
    )
    bal = StockBalance.objects.get(business=biz, item=goods, warehouse=wh)
    assert bal.qty_milli == 10_000
    assert bal.value_rial == 1_000_000

    s1 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/08"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=5_000, unit_price_rial=300_000)],
        actor=acc,
    )
    s2 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/09"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=5_000, unit_price_rial=300_000)],
        actor=acc,
    )
    assert s1.total_cost_rial == 500_000
    assert s2.total_cost_rial == 500_000


@pytest.mark.django_db
def test_fix04_stock_count_shortage_zero_avg_no_manual_valuation(p1_env):
    biz = p1_env["business"]
    wh = p1_env["wh"]
    goods = p1_env["goods"]
    acc = p1_env["accountant"]

    bal = ensure_stock_balance_row(business=biz, item=goods, warehouse=wh)
    record_inbound_stock(
        bal=bal,
        item=goods,
        warehouse=wh,
        effective_date=jalali_to_gregorian("1405/01/02"),
        qty_milli=5_000,
        value_rial=0,
        source_type="opening_batch",
        source_id=1,
        source_line_id=1,
    )
    sc = post_stock_count(
        business=biz,
        effective_date=jalali_to_gregorian("1405/01/05"),
        lines=[StockCountLineInput(item=goods, counted_qty_milli=0)],
        actor=acc,
    )
    assert sc.status == StockCount.STATUS_POSTED
    assert JournalLine.objects.filter(journal_entry__business=biz, account__code="5102").count() == 0
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix05_stock_count_on_negative_stock_rejected(p1_env):
    biz = p1_env["business"]
    wh = p1_env["wh"]
    goods = p1_env["goods"]
    vendor = p1_env["vendor"]
    customer = p1_env["customer"]
    acc = p1_env["accountant"]

    _seed_last_purchase_price(biz, wh, goods, vendor, acc, price=100_000)

    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, unit_price_rial=200_000)],
        confirm_warnings=True,
        actor=acc,
    )
    je_count_before = JournalEntry.objects.filter(business=biz).count()
    with pytest.raises(ValidationError, match="موجودی سیستمی"):
        post_stock_count(
            business=biz,
            effective_date=jalali_to_gregorian("1405/01/11"),
            lines=[StockCountLineInput(item=goods, counted_qty_milli=0)],
            actor=acc,
        )
    assert StockCount.objects.filter(business=biz, status=StockCount.STATUS_POSTED).count() == 0
    assert JournalEntry.objects.filter(business=biz).count() == je_count_before


@pytest.mark.django_db
def test_fix06_cumulative_return_after_reversed_return(p1_env):
    biz = p1_env["business"]
    goods = p1_env["goods"]
    vendor = p1_env["vendor"]
    acc = p1_env["accountant"]

    # Buy 3 units @ total 100,000 (unit_price 33,334 * 3 - invoice_discount 2 = 100,000)
    purch = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=3_000, unit_price_rial=33_334)],
        invoice_discount_rial=2,
        actor=acc,
    )
    assert purch.net_total_rial == 100_000
    ref_line = purch.lines.first()

    r1 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE_RETURN,
        effective_date=jalali_to_gregorian("1405/01/06"),
        party=vendor,
        reference_invoice=purch,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, reference_line=ref_line)],
        actor=acc,
    )
    r2 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE_RETURN,
        effective_date=jalali_to_gregorian("1405/01/07"),
        party=vendor,
        reference_invoice=purch,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, reference_line=ref_line)],
        actor=acc,
    )
    reverse_invoice(
        invoice=r2,
        effective_date=jalali_to_gregorian("1405/01/08"),
        reason="معکوس برگشت دوم",
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE_RETURN,
        effective_date=jalali_to_gregorian("1405/01/09"),
        party=vendor,
        reference_invoice=purch,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, reference_line=ref_line)],
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE_RETURN,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=vendor,
        reference_invoice=purch,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, reference_line=ref_line)],
        actor=acc,
    )

    active_return_sum = int(
        Invoice.objects.filter(
            business=biz,
            reference_invoice=purch,
            invoice_type=Invoice.TYPE_PURCHASE_RETURN,
            status=Invoice.STATUS_POSTED,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    assert active_return_sum == 100_000
    assert JournalLine.objects.filter(journal_entry__business=biz, account__code="5101").count() == 0
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix02b_1_sales_return_in_negative_stock_consumes_uncovered(p1_env):
    """Fix-02b.1: Sales return consuming negative stock records kind='returned' settlement on reference line."""
    biz = p1_env["business"]
    goods = p1_env["goods"]
    customer = p1_env["customer"]
    vendor = p1_env["vendor"]
    acc = p1_env["accountant"]
    mgr = p1_env["manager"]

    update_item_negative_policy(
        item=goods, negative_stock_policy=Item.NEG_ALLOW, reason="مجاز", actor=mgr
    )
    # Seed last_purchase_unit_cost = 100,000 and bring stock back to 0
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=100_000)],
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/01"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=150_000)],
        actor=acc,
    )

    sale_b = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/02"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=2_000, unit_price_rial=150_000)],
        confirm_warnings=True,
        actor=acc,
    )
    sale_a = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/03"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, unit_price_rial=150_000)],
        confirm_warnings=True,
        actor=acc,
    )
    line_b = sale_b.lines.first()
    line_a = sale_a.lines.first()

    # Full return of B -> consumes 2 units of uncovered negative stock
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=jalali_to_gregorian("1405/01/04"),
        party=customer,
        reference_invoice=sale_b,
        lines=[InvoiceLineInput(item=goods, qty_milli=2_000, reference_line=line_b)],
        actor=acc,
    )

    # Buy 10 x 120,000 -> P-17 = 80,000 must go ONLY to line_a
    purch = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/05"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=120_000)],
        actor=acc,
    )
    p17_debit = sum(
        l.debit for l in purch.journal_entry.lines.filter(rule_code="P-17", account__code="5101")
    )
    assert p17_debit == 80_000
    line_a.refresh_from_db()
    line_b.refresh_from_db()
    assert line_a.final_total_cost_rial == 480_000
    assert line_b.provisional_settlements.filter(
        kind="p17", status="active"
    ).count() == 0

    # Full return of A -> inbound value 480,000
    ret_a = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=jalali_to_gregorian("1405/01/06"),
        party=customer,
        reference_invoice=sale_a,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, reference_line=line_a)],
        actor=acc,
    )
    assert ret_a.lines.first().total_cost_rial == 480_000
    assert check_integrity(biz) == []


@pytest.mark.django_db
def test_fix02b_2_reverse_into_negative_stock_policy_guard(p1_env):
    """Fix-02b.2 & 3: Reversing inbound that puts stock negative enforces item negative policy and confirm_warnings."""
    biz = p1_env["business"]
    goods = p1_env["goods"]
    customer = p1_env["customer"]
    vendor = p1_env["vendor"]
    acc = p1_env["accountant"]
    mgr = p1_env["manager"]

    update_item_negative_policy(
        item=goods, negative_stock_policy=Item.NEG_ALLOW, reason="مجاز", actor=mgr
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=100_000)],
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/01"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, unit_price_rial=150_000)],
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/02"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=4_000, unit_price_rial=150_000)],
        confirm_warnings=True,
        actor=acc,
    )
    purch = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/03"),
        party=vendor,
        lines=[InvoiceLineInput(item=goods, qty_milli=10_000, unit_price_rial=120_000)],
        actor=acc,
    )

    update_item_negative_policy(
        item=goods, negative_stock_policy=Item.NEG_BLOCK, reason="منع", actor=mgr
    )
    with pytest.raises(ValidationError):
        reverse_invoice(
            invoice=purch,
            effective_date=jalali_to_gregorian("1405/01/04"),
            reason="معکوس خرید به موجودی منفی",
            actor=acc,
        )

    # Switch back to allow: requires confirm_warnings=True
    update_item_negative_policy(
        item=goods, negative_stock_policy=Item.NEG_ALLOW, reason="مجاز مجدد", actor=mgr
    )
    with pytest.raises(ValidationError):
        reverse_invoice(
            invoice=purch,
            effective_date=jalali_to_gregorian("1405/01/04"),
            reason="بدون تایید هشدار",
            actor=acc,
        )
    reverse_invoice(
        invoice=purch,
        effective_date=jalali_to_gregorian("1405/01/04"),
        reason="با تایید هشدار",
        actor=acc,
        confirm_warnings=True,
    )
    assert check_integrity(biz) == []

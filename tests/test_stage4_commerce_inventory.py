"""PostgreSQL tests for Stage 4: Costing, Invoices, Returns, StockCount, and Stock Concurrency."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.core.exceptions import ValidationError
from django.db import connections
from django.urls import reverse

from apps.commerce.models import Invoice
from apps.commerce.services import (
    InvoiceLineInput,
    allocate_proportional,
    create_draft_invoice,
    create_party,
    ensure_walkin_party,
    post_invoice,
    preflight_invoice,
    reverse_invoice,
)
from apps.core.models import AuditEvent, Business, BusinessMembership, Role, User
from apps.core.permissions import ROLE_ACCOUNTANT, ROLE_MANAGER
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockBalance, StockMovement
from apps.inventory.services import (
    StockCountLineInput,
    create_item,
    ensure_default_warehouse,
    post_stock_count,
    rebuild_stock_balance,
    update_item_negative_policy,
)
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.reporting.reconciliation import control_reconciliation_report


@pytest.fixture
def s4_env(db, business, manager_user, accountant_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=manager_user,
    )
    wh = ensure_default_warehouse(business)
    walkin = ensure_walkin_party(business)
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
    return {
        "fy": fy,
        "wh": wh,
        "walkin": walkin,
        "customer": customer,
        "vendor": vendor,
        "item": item,
    }


@pytest.mark.django_db
def test_t01_and_t06_moving_weighted_avg_and_cumulative_returns(
    business, s4_env, accountant_user
):
    """T-01 & T-06: Moving weighted average + sales return cumulative method + over-return rejected."""
    fy = s4_env["fy"]
    wh = s4_env["wh"]
    customer = s4_env["customer"]
    vendor = s4_env["vendor"]
    item = s4_env["item"]

    # Buy 10 x 100,000 and 10 x 120,000 -> avg 110,000, value 2,200,000
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/10"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=10_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/12"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=10_000, unit_price_rial=120_000)],
        actor=accountant_user,
    )
    bal = StockBalance.objects.get(business=business, item=item, warehouse=wh)
    assert (bal.qty_milli, bal.value_rial) == (20_000, 2_200_000)

    # Credit Sale 5 x 200,000
    sale = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/15"),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=5_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    sale_je = {l.account.code: (l.debit, l.credit) for l in sale.journal_entry.lines.all()}
    assert sale_je["1104"] == (1_000_000, 0)
    assert sale_je["4101"] == (0, 1_000_000)
    assert sale_je["5101"] == (550_000, 0)
    assert sale_je["1106"] == (0, 550_000)

    bal.refresh_from_db()
    assert (bal.qty_milli, bal.value_rial) == (15_000, 1_650_000)

    # T-06 Part 1: Return 2 of 5 -> 4103 Dr 400k, 1104 Cr 400k, 1106 Dr 220k, 5101 Cr 220k
    sale_line = sale.lines.first()
    ret = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=jalali_to_gregorian("1405/01/16"),
        party=customer,
        reference_invoice=sale,
        lines=[InvoiceLineInput(reference_line=sale_line, qty_milli=2_000)],
        actor=accountant_user,
    )
    ret_je = {l.account.code: (l.debit, l.credit) for l in ret.journal_entry.lines.all()}
    assert ret_je["4103"] == (400_000, 0)
    assert ret_je["1104"] == (0, 400_000)
    assert ret_je["1106"] == (220_000, 0)
    assert ret_je["5101"] == (0, 220_000)

    # Return 4 more (remaining 3) -> rejected
    with pytest.raises(ValidationError):
        post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_SALES_RETURN,
            effective_date=jalali_to_gregorian("1405/01/17"),
            party=customer,
            reference_invoice=sale,
            lines=[InvoiceLineInput(reference_line=sale_line, qty_milli=4_000)],
            actor=accountant_user,
        )

    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True

    # T-06 Part 2: 3-unit line totaling 100,000 -> 3 single-unit returns: 33,333 / 33,334 / 33,333
    item2 = create_item(
        business=business, item_type=Item.TYPE_GOODS, code="ITM-3U", name="کالای ۳ عددی", actor=accountant_user
    )
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/01/20"),
        party=vendor,
        lines=[InvoiceLineInput(item=item2, qty_milli=3_000, unit_price_rial=33_333)],
        direct_cost_rial=1,  # 99,999 + 1 = 100,000 exact total cost
        actor=accountant_user,
    )
    sale3 = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/01/21"),
        party=customer,
        lines=[
            InvoiceLineInput(
                item=item2,
                qty_milli=3_000,
                unit_price_rial=35_000,
                line_discount_rial=5_000,  # 105,000 - 5,000 = 100,000 net
            )
        ],
        actor=accountant_user,
    )
    s3_line = sale3.lines.first()
    assert s3_line.net_amount_rial == 100_000
    assert s3_line.final_total_cost_rial == 100_000

    ret_amounts = []
    ret_costs = []
    for day in ("1405/01/22", "1405/01/23", "1405/01/24"):
        r = post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_SALES_RETURN,
            effective_date=jalali_to_gregorian(day),
            party=customer,
            reference_invoice=sale3,
            lines=[InvoiceLineInput(reference_line=s3_line, qty_milli=1_000)],
            actor=accountant_user,
        )
        ret_amounts.append(r.net_total_rial)
        ret_costs.append(r.total_cost_rial)

    assert ret_amounts == [33_333, 33_334, 33_333]
    assert ret_costs == [33_333, 33_334, 33_333]
    assert sum(ret_amounts) == 100_000
    assert sum(ret_costs) == 100_000


@pytest.mark.django_db
def test_t02_outbound_last_units_exact_remainder(business, s4_env, accountant_user):
    """T-02: Buy 3 units for total 100,000; sell 1 -> 33,333; sell 1 -> 33,333; sell 1 -> 33,334."""
    wh = s4_env["wh"]
    customer = s4_env["customer"]
    vendor = s4_env["vendor"]
    item = s4_env["item"]

    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/02/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=3_000, unit_price_rial=33_333)],
        direct_cost_rial=1,  # total capitalized cost = 100,000
        actor=accountant_user,
    )

    costs = []
    for day in ("1405/02/02", "1405/02/03", "1405/02/04"):
        inv = post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_SALES,
            effective_date=jalali_to_gregorian(day),
            party=customer,
            lines=[InvoiceLineInput(item=item, qty_milli=1_000, unit_price_rial=50_000)],
            actor=accountant_user,
        )
        costs.append(inv.total_cost_rial)

    assert costs == [33_333, 33_333, 33_334]
    bal = StockBalance.objects.get(business=business, item=item, warehouse=wh)
    assert (bal.qty_milli, bal.value_rial) == (0, 0)
    assert rebuild_stock_balance(business=business, item=item, warehouse=wh)["value_diff"] == 0


@pytest.mark.django_db
def test_t03_t04_negative_stock_p17_reval_and_sales_return_final_cost(
    business, s4_env, manager_user, accountant_user
):
    """T-03 & T-04: Negative stock provisional cost, P-17 revaluation, partial coverage, and return at final cost."""
    fy = s4_env["fy"]
    wh = s4_env["wh"]
    customer = s4_env["customer"]
    vendor = s4_env["vendor"]
    item = s4_env["item"]

    update_item_negative_policy(
        item=item,
        negative_stock_policy=Item.NEG_ALLOW,
        reason="فعال‌سازی موجودی منفی برای تست T-03",
        actor=manager_user,
    )

    # Establish last_purchase_unit_cost = 100,000 then sell out to 0
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/03/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=1_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/03/02"),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=1_000, unit_price_rial=150_000)],
        actor=accountant_user,
    )

    # T-03: Sell 4 units at provisional 100,000 = 400,000
    neg_sale = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/03/03"),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=4_000, unit_price_rial=200_000)],
        confirm_warnings=True,
        actor=accountant_user,
    )
    assert neg_sale.is_provisional_cost is True
    assert neg_sale.total_cost_rial == 400_000

    # Purchase 10 x 120,000 -> P-17 = 80,000 (Dr 5101 / Cr 1106) inside SAME JournalEntry
    purch = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/03/04"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=10_000, unit_price_rial=120_000)],
        actor=accountant_user,
    )
    p17_lines = list(purch.journal_entry.lines.filter(rule_code="P-17"))
    assert len(p17_lines) == 2
    assert {(l.account.code, l.debit, l.credit) for l in p17_lines} == {
        ("5101", 80_000, 0),
        ("1106", 0, 80_000),
    }

    reval_mv = StockMovement.objects.get(
        business=business, item=item, movement_type=StockMovement.TYPE_NEGATIVE_REVAL
    )
    assert (reval_mv.qty_milli, reval_mv.value_rial, reval_mv.direction) == (
        0,
        80_000,
        StockMovement.DIR_OUT,
    )

    bal = StockBalance.objects.get(business=business, item=item, warehouse=wh)
    assert (bal.qty_milli, bal.value_rial, bal.uncovered_negative_qty_milli) == (
        6_000,
        720_000,
        0,
    )
    rebuilt = rebuild_stock_balance(business=business, item=item, warehouse=wh)
    assert (rebuilt["qty_diff"], rebuilt["value_diff"]) == (0, 0)
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True

    # Sales return after P-17 must use final cost (120,000), not provisional (100,000)
    neg_sale_line = neg_sale.lines.first()
    neg_sale_line.refresh_from_db()
    assert neg_sale_line.final_total_cost_rial == 480_000
    ret_after_p17 = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=jalali_to_gregorian("1405/03/05"),
        party=customer,
        reference_invoice=neg_sale,
        lines=[InvoiceLineInput(reference_line=neg_sale_line, qty_milli=1_000)],
        actor=accountant_user,
    )
    assert ret_after_p17.total_cost_rial == 120_000

    # T-04: Partial negative stock coverage on a separate item
    item_t04 = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="ITM-T04",
        name="کالای T-04",
        negative_stock_policy=Item.NEG_ALLOW,
        actor=accountant_user,
    )
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/03/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=item_t04, qty_milli=1_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/03/02"),
        party=customer,
        lines=[InvoiceLineInput(item=item_t04, qty_milli=5_000, unit_price_rial=150_000)],
        confirm_warnings=True,
        actor=accountant_user,
    )
    purch_t04 = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/03/03"),
        party=vendor,
        lines=[InvoiceLineInput(item=item_t04, qty_milli=3_000, unit_price_rial=120_000)],
        actor=accountant_user,
    )
    assert {(l.account.code, l.debit, l.credit) for l in purch_t04.journal_entry.lines.filter(rule_code="P-17")} == {
        ("5101", 60_000, 0),
        ("1106", 0, 60_000),
    }
    bal_t04 = StockBalance.objects.get(business=business, item=item_t04, warehouse=wh)
    assert (
        bal_t04.qty_milli,
        bal_t04.value_rial,
        bal_t04.uncovered_negative_qty_milli,
        bal_t04.uncovered_negative_value_rial,
    ) == (-1_000, -100_000, 1_000, 100_000)
    assert rebuild_stock_balance(business=business, item=item_t04, warehouse=wh)["value_diff"] == 0
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True


@pytest.mark.django_db
def test_t05_preflight_non_consumption_and_block_vs_allow(
    business, s4_env, manager_user, accountant_user
):
    """T-05: Blocked sale leaves no side effects; allow override + preflight doesn't consume idempotency_key."""
    wh = s4_env["wh"]
    customer = s4_env["customer"]
    vendor = s4_env["vendor"]
    item = s4_env["item"]

    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/04/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=2_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )

    # Stock 2, sell 3 under block -> rejected with AuditEvent and no side effects
    with pytest.raises(ValidationError):
        post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_SALES,
            effective_date=jalali_to_gregorian("1405/04/02"),
            party=customer,
            lines=[InvoiceLineInput(item=item, qty_milli=3_000, unit_price_rial=150_000)],
            actor=accountant_user,
        )
    bal = StockBalance.objects.get(business=business, item=item, warehouse=wh)
    assert bal.qty_milli == 2_000
    assert AuditEvent.objects.filter(
        business=business, event_type="invoice_post_rejected", status=AuditEvent.STATUS_REJECTED
    ).exists()

    # Override item policy to allow (business remains block)
    update_item_negative_policy(
        item=item,
        negative_stock_policy=Item.NEG_ALLOW,
        reason="مجوز موردی فروش",
        actor=manager_user,
    )
    draft = create_draft_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/04/02"),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=3_000, unit_price_rial=150_000)],
        actor=accountant_user,
    )

    # Preflight does NOT consume idempotency_key
    pf = preflight_invoice(business=business, invoice=draft)
    assert pf["can_post"] is True
    assert pf["requires_confirm"] is True
    assert len(pf["warnings"]) == 1

    # Posting without confirm_warnings fails and does NOT consume idempotency_key
    with pytest.raises(ValidationError):
        post_invoice(
            business=business,
            actor=accountant_user,
            draft_invoice=draft,
            idempotency_key="idem-t05-key",
            confirm_warnings=False,
        )

    # Now confirm with the SAME idempotency_key succeeds
    posted = post_invoice(
        business=business,
        actor=accountant_user,
        draft_invoice=draft,
        idempotency_key="idem-t05-key",
        confirm_warnings=True,
    )
    assert posted.status == Invoice.STATUS_POSTED
    assert AuditEvent.objects.filter(
        business=business,
        event_type="invoice_posted",
        resource_id=str(posted.pk),
        flags__contains=["negative_inventory"],
    ).exists()


@pytest.mark.django_db
def test_t09_discounts_direct_cost_and_purchase_return_p07(
    business, s4_env, accountant_user
):
    """T-09: Largest Remainder discount allocation, D-02 direct cost, and P-07 purchase return."""
    fy = s4_env["fy"]
    wh = s4_env["wh"]
    vendor = s4_env["vendor"]
    item = s4_env["item"]

    assert allocate_proportional(100_000, [100_000, 200_000, 300_000]) == [
        16_667,
        33_333,
        50_000,
    ]

    # Service-only purchase with direct_cost > 0 rejected (D-02)
    srv = create_item(
        business=business, item_type=Item.TYPE_SERVICE, code="SRV-1", name="خدمت", actor=accountant_user
    )
    with pytest.raises(ValidationError):
        post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_PURCHASE,
            effective_date=jalali_to_gregorian("1405/05/01"),
            party=vendor,
            lines=[InvoiceLineInput(item=srv, qty_milli=1_000, unit_price_rial=100_000)],
            direct_cost_rial=10_000,
            actor=accountant_user,
        )

    # Buy 10 x 100,000 + vendor freight 50,000 -> Dr 1106 1,050,000 / Cr 2101 1,050,000
    purch = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/05/02"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=10_000, unit_price_rial=100_000)],
        direct_cost_rial=50_000,
        actor=accountant_user,
    )
    p_je = {l.account.code: (l.debit, l.credit) for l in purch.journal_entry.lines.all()}
    assert p_je["1106"] == (1_050_000, 0)
    assert p_je["2101"] == (0, 1_050_000)

    # Purchase Return 2 of 10 with 5,000 refunded freight -> Dr 2101 205,000, Dr 6104 5,000, Cr 1106 210,000
    p_line = purch.lines.first()
    pret = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE_RETURN,
        effective_date=jalali_to_gregorian("1405/05/03"),
        party=vendor,
        reference_invoice=purch,
        lines=[InvoiceLineInput(reference_line=p_line, qty_milli=2_000)],
        refunded_direct_cost_rial=5_000,
        actor=accountant_user,
    )
    pr_je = {l.account.code: (l.debit, l.credit) for l in pret.journal_entry.lines.all()}
    assert pr_je["2101"] == (205_000, 0)
    assert pr_je["6104"] == (5_000, 0)
    assert pr_je["1106"] == (0, 210_000)

    # Purchase return exceeding stock rejected even under allow (D-06)
    with pytest.raises(ValidationError):
        post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_PURCHASE_RETURN,
            effective_date=jalali_to_gregorian("1405/05/04"),
            party=vendor,
            reference_invoice=purch,
            lines=[InvoiceLineInput(reference_line=p_line, qty_milli=9_000)],
            actor=accountant_user,
        )

    assert rebuild_stock_balance(business=business, item=item, warehouse=wh)["value_diff"] == 0
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True


@pytest.mark.django_db
def test_t16_t17_and_invoice_reversal(business, s4_env, manager_user, accountant_user):
    """T-16 (D-08 backdated floor), T-17 (StockCount P-15/P-16), and Invoice reversal rules."""
    fy = s4_env["fy"]
    wh = s4_env["wh"]
    customer = s4_env["customer"]
    vendor = s4_env["vendor"]
    item = s4_env["item"]
    other_item = create_item(
        business=business, item_type=Item.TYPE_GOODS, code="ITM-OTH", name="کالای دوم", actor=accountant_user
    )

    # Buy 15 x 110,000 on 1405/06/10
    purch = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/06/10"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=15_000, unit_price_rial=110_000)],
        actor=accountant_user,
    )

    # T-16: Purchase dated before existing movement of same item rejected; different item accepted
    with pytest.raises(ValidationError):
        post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_PURCHASE,
            effective_date=jalali_to_gregorian("1405/06/05"),
            party=vendor,
            lines=[InvoiceLineInput(item=item, qty_milli=1_000, unit_price_rial=100_000)],
            actor=accountant_user,
        )
    ok_other = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/06/05"),
        party=vendor,
        lines=[InvoiceLineInput(item=other_item, qty_milli=1_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )
    assert ok_other.status == Invoice.STATUS_POSTED

    # T-17 Part 1: Stock 15 @ 110k, count 13 -> P-15 Dr 5102 220,000 / Cr 1106 220,000
    sc1 = post_stock_count(
        business=business,
        effective_date=jalali_to_gregorian("1405/06/11"),
        lines=[StockCountLineInput(item=item, counted_qty_milli=13_000)],
        actor=accountant_user,
    )
    sc1_je = {l.account.code: (l.debit, l.credit) for l in sc1.journal_entry.lines.all()}
    assert sc1_je["5102"] == (220_000, 0)
    assert sc1_je["1106"] == (0, 220_000)

    # T-17 Part 2: StockCount surplus while item is negative covers 5101 first, not fake 5102 profit
    neg_item = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="ITM-SC-NEG",
        name="کالای شمارش منفی",
        negative_stock_policy=Item.NEG_ALLOW,
        actor=accountant_user,
    )
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/06/10"),
        party=vendor,
        lines=[InvoiceLineInput(item=neg_item, qty_milli=1_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )
    post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/06/11"),
        party=customer,
        lines=[InvoiceLineInput(item=neg_item, qty_milli=3_000, unit_price_rial=150_000)],
        confirm_warnings=True,
        actor=accountant_user,
    )
    # Now neg_item is -2 (uncovered 200,000). Count +1 (diff +3) at unit valuation 120,000
    sc2 = post_stock_count(
        business=business,
        effective_date=jalali_to_gregorian("1405/06/12"),
        lines=[StockCountLineInput(item=neg_item, counted_qty_milli=1_000, unit_valuation_rial=120_000)],
        actor=accountant_user,
    )
    # 5102 should ONLY be credited 120,000 (for the +1 positive surplus), while 200,000 settles 5101
    je_5102 = sum(l.credit - l.debit for l in sc2.journal_entry.lines.filter(account__code="5102"))
    assert je_5102 == 120_000
    assert rebuild_stock_balance(business=business, item=neg_item, warehouse=wh)["value_diff"] == 0

    # Invoice reversal blocked when return exists; allowed after reversing return
    sale = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1405/06/15"),
        party=customer,
        lines=[InvoiceLineInput(item=item, qty_milli=2_000, unit_price_rial=200_000)],
        actor=accountant_user,
    )
    ret = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=jalali_to_gregorian("1405/06/16"),
        party=customer,
        reference_invoice=sale,
        lines=[InvoiceLineInput(reference_line=sale.lines.first(), qty_milli=1_000)],
        actor=accountant_user,
    )
    with pytest.raises(ValidationError):
        reverse_invoice(
            invoice=sale,
            effective_date=jalali_to_gregorian("1405/06/17"),
            reason="دارای برگشت است",
            actor=accountant_user,
        )
    reverse_invoice(
        invoice=ret,
        effective_date=jalali_to_gregorian("1405/06/17"),
        reason="لغو برگشت",
        actor=accountant_user,
    )
    reverse_invoice(
        invoice=sale,
        effective_date=jalali_to_gregorian("1405/06/18"),
        reason="لغو فروش",
        actor=accountant_user,
    )
    assert control_reconciliation_report(fiscal_year=fy)["all_reconciled"] is True


@pytest.mark.django_db(transaction=True)
def test_t24_concurrent_stock_sale_last_unit():
    """T-24 stock concurrency: two threads selling the last 1 unit under block -> strictly 1 succeeds."""
    roles = Role.ensure_defaults()
    biz = Business.objects.create(name="همزمانی انبار", code="concurrent-stock")
    mgr = User.objects.create_user(username="cmgr", password="StrongPass123!")
    acc = User.objects.create_user(username="cacc", password="StrongPass123!")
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
    wh = ensure_default_warehouse(biz)
    customer = create_party(business=biz, name="خریدار", is_customer=True, actor=acc)
    vendor = create_party(business=biz, name="فروشنده", is_customer=False, is_vendor=True, actor=acc)
    item = create_item(
        business=biz,
        item_type=Item.TYPE_GOODS,
        code="CONC-1",
        name="کالای تک‌عددی",
        negative_stock_policy=Item.NEG_BLOCK,
        actor=acc,
    )
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/07/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=1_000, unit_price_rial=100_000)],
        actor=acc,
    )

    def sell_one(_):
        try:
            post_invoice(
                business=biz,
                invoice_type=Invoice.TYPE_SALES,
                effective_date=jalali_to_gregorian("1405/07/02"),
                party=customer,
                lines=[InvoiceLineInput(item=item, qty_milli=1_000, unit_price_rial=150_000)],
                actor=acc,
            )
            return "ok"
        except ValidationError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(sell_one, [1, 2]))

    assert sorted(results) == ["ok", "rejected"]
    bal = StockBalance.objects.get(business=biz, item=item, warehouse=wh)
    assert (bal.qty_milli, bal.value_rial) == (0, 0)


@pytest.mark.django_db
def test_stage4_rtl_ui_views(client, business, s4_env, manager_user, accountant_user):
    item = s4_env["item"]
    vendor = s4_env["vendor"]
    purch = post_invoice(
        business=business,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=jalali_to_gregorian("1405/08/01"),
        party=vendor,
        lines=[InvoiceLineInput(item=item, qty_milli=5_000, unit_price_rial=100_000)],
        actor=accountant_user,
    )

    client.force_login(manager_user)
    for url in (
        reverse("commerce:invoice_list"),
        reverse("commerce:invoice_create"),
        reverse("commerce:invoice_detail", args=[purch.id]),
        reverse("commerce:invoice_return", args=[purch.id]),
        reverse("inventory:item_kardex", args=[item.id]),
        reverse("inventory:stock_count_list"),
    ):
        resp = client.get(url)
        assert resp.status_code == 200
        assert 'dir="rtl"' in resp.content.decode("utf-8")

    print_resp = client.get(reverse("commerce:invoice_print", args=[purch.id]))
    assert print_resp.status_code == 200
    assert "صورتحساب داخلی — غیرمالیاتی" in print_resp.content.decode("utf-8")

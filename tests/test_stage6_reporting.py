"""PostgreSQL tests for Stage 6: Reporting, Reconciliation (T-19), Staged Import (T-22), Exports, Permissions."""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import Workbook

from apps.commerce.models import Invoice, Party
from apps.commerce.services import InvoiceLineInput, create_party, post_invoice
from apps.core.models import AuditEvent, Business, BusinessMembership, Role, User
from apps.core.permissions import ROLE_ACCOUNTANT, ROLE_MANAGER, ROLE_OPERATOR
from apps.core.types import jalali_to_gregorian
from apps.inventory.models import Item, StockBalance, StockCount
from apps.inventory.services import (
    StockCountLineInput,
    create_item,
    ensure_default_warehouse,
    post_stock_count,
)
from apps.ledger.models import Account
from apps.ledger.reports import trial_balance_report
from apps.ledger.services import JournalLineInput, create_fiscal_year, post_journal_entry, seed_default_coa
from apps.reporting.exporters import build_portable_export_zip, export_table_csv, sanitize_spreadsheet_cell
from apps.reporting.importers import commit_import_batch, stage_import_file
from apps.reporting.models import ImportBatch
from apps.reporting.reconciliation import control_reconciliation_report
from apps.reporting.services import (
    cash_bank_summary_report,
    dashboard_kpis,
    gross_profit_report,
    inventory_rebuild_report,
    inventory_status_report,
    negative_provisional_stock_report,
    open_invoices_report,
    party_aging_report,
    party_balances_report,
    party_statement_report,
    sales_purchase_report,
    simple_balance_sheet_report,
    simple_income_statement_report,
    unallocated_advances_report,
)
from apps.treasury.models import Allocation, CashTransaction, FinancialAccount, OpeningBatchLine
from apps.treasury.services import (
    OpeningLineInput,
    allocate_amount,
    create_financial_account,
    post_cash_sale_invoice,
    post_cash_transaction,
    post_opening_balance,
    reverse_cash_transaction,
)


@pytest.fixture
def s6_env(db, business, manager_user, accountant_user, operator_user):
    seed_default_coa(business, manager_user)
    fy = create_fiscal_year(
        business=business,
        name="سال مالی ۱۴۰۴",
        start_date=jalali_to_gregorian("1404/01/01"),
        end_date=jalali_to_gregorian("1404/12/29"),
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
        name="بانک ملی",
        account_number="9876543210",
        actor=accountant_user,
    )
    customer = create_party(
        business=business,
        name="مشتری اطلس",
        is_customer=True,
        is_vendor=False,
        actor=accountant_user,
    )
    vendor = create_party(
        business=business,
        name="تامین‌کننده پارس",
        is_customer=True,
        is_vendor=True,
        actor=accountant_user,
    )
    item_goods = create_item(
        business=business,
        item_type=Item.TYPE_GOODS,
        code="101",
        name="کیبورد مکانیکی",
        default_sale_price=2_000_000,
        actor=accountant_user,
    )
    item_svc = create_item(
        business=business,
        item_type=Item.TYPE_SERVICE,
        code="201",
        name="نصب و راه‌اندازی",
        default_sale_price=500_000,
        actor=accountant_user,
    )
    return {
        "business": business,
        "fy": fy,
        "wh": wh,
        "cash_acc": cash_acc,
        "bank_acc": bank_acc,
        "customer": customer,
        "vendor": vendor,
        "item_goods": item_goods,
        "item_svc": item_svc,
        "manager": manager_user,
        "accountant": accountant_user,
        "operator": operator_user,
    }


@pytest.mark.django_db
def test_t19_full_cycle_reconciliation_trial_balance_and_reports(s6_env):
    """T-19: Full clean-business operational cycle -> 0 diff on all 6 control accounts + balanced TB (levels 1/2/3)."""
    biz = s6_env["business"]
    fy = s6_env["fy"]
    wh = s6_env["wh"]
    cash_acc = s6_env["cash_acc"]
    bank_acc = s6_env["bank_acc"]
    customer = s6_env["customer"]
    vendor = s6_env["vendor"]
    goods = s6_env["item_goods"]
    svc = s6_env["item_svc"]
    acc_user = s6_env["accountant"]

    d0 = jalali_to_gregorian("1404/01/05")
    d1 = jalali_to_gregorian("1404/01/10")
    d2 = jalali_to_gregorian("1404/01/15")
    d3 = jalali_to_gregorian("1404/02/01")
    d4 = jalali_to_gregorian("1404/03/20")

    # 1. Opening Balance (P-18): cash + bank + customer AR + vendor AP + opening inventory
    post_opening_balance(
        business=biz,
        effective_date=d0,
        lines=[
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_CASH_BANK,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=10_000_000,
                financial_account=cash_acc,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_CASH_BANK,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=50_000_000,
                financial_account=bank_acc,
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_PARTY,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=3_000_000,
                party=customer,
                party_account_code="1104",
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_PARTY,
                direction=OpeningBatchLine.DIR_CREDIT,
                amount_rial=4_000_000,
                party=vendor,
                party_account_code="2101",
            ),
            OpeningLineInput(
                line_kind=OpeningBatchLine.KIND_INVENTORY,
                direction=OpeningBatchLine.DIR_DEBIT,
                amount_rial=10_000_000,
                item=goods,
                warehouse=wh,
                qty_milli=10_000,  # 10 units @ 1,000,000
            ),
        ],
        actor=acc_user,
    )

    # 2. Purchase (P-05) with freight & discount: 10 more units
    purch = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_PURCHASE,
        effective_date=d1,
        party=vendor,
        lines=[
            InvoiceLineInput(
                item=goods,
                qty_milli=10_000,
                unit_price_rial=1_200_000,
                line_discount_rial=500_000,
            )
        ],
        direct_cost_rial=500_000,  # net = 12,000,000 - 500,000 + 500,000 = 12,000,000
        actor=acc_user,
    )

    # 3. Credit Sale (P-01 + P-02 service)
    sale1 = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=d2,
        party=customer,
        lines=[
            InvoiceLineInput(item=goods, qty_milli=5_000, unit_price_rial=2_000_000, line_discount_rial=200_000),
            InvoiceLineInput(item=svc, qty_milli=2_000, unit_price_rial=500_000),
        ],
        invoice_discount_rial=300_000,
        actor=acc_user,
    )

    # 4. POS Cash Sale (P-03 -> 1103 in_transit)
    biz.pos_settlement_account_code = Business.POS_IN_TRANSIT
    biz.save(update_fields=["pos_settlement_account_code"])
    sale_pos, pos_rcpt, _ = post_cash_sale_invoice(
        business=biz,
        effective_date=d2,
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=3_000, unit_price_rial=2_100_000)],
        financial_account=bank_acc,
        method=CashTransaction.METHOD_POS,
        actor=acc_user,
    )

    # 5. Sales Return (P-04): return 1 unit from sale1
    sale1_goods_line = sale1.lines.filter(item=goods).first()
    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES_RETURN,
        effective_date=d3,
        party=customer,
        reference_invoice=sale1,
        lines=[InvoiceLineInput(item=goods, qty_milli=1_000, reference_line=sale1_goods_line)],
        actor=acc_user,
    )

    # 6. Receipt (P-08) + partial allocation + unallocated advance
    rcpt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_RECEIPT,
        effective_date=d3,
        amount_rial=6_000_000,
        financial_account=bank_acc,
        method=CashTransaction.METHOD_BANK_TRANSFER,
        party=customer,
        actor=acc_user,
    )
    allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=rcpt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=sale1.id,
        amount_rial=4_000_000,
        actor=acc_user,
    )

    # 7. Vendor Payment (P-09) allocated to purchase + Cash Expense (P-10) + Transfer (P-12) + POS Settlement (P-13) + Owner Draw (P-14)
    pmt = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_PAYMENT,
        effective_date=d3,
        amount_rial=8_000_000,
        financial_account=bank_acc,
        method=CashTransaction.METHOD_BANK_TRANSFER,
        party=vendor,
        actor=acc_user,
    )
    allocate_amount(
        business=biz,
        source_type=Allocation.SOURCE_CASH_TX,
        source_id=pmt.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=purch.id,
        amount_rial=8_000_000,
        actor=acc_user,
    )
    post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_EXPENSE_CASH,
        effective_date=d3,
        amount_rial=600_000,
        financial_account=cash_acc,
        method=CashTransaction.METHOD_CASH,
        contra_account="6102",
        description="اجاره ماهانه",
        actor=acc_user,
    )
    post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_TRANSFER,
        effective_date=d3,
        amount_rial=2_000_000,
        fee_rial=10_000,
        financial_account=bank_acc,
        destination_financial_account=cash_acc,
        actor=acc_user,
    )
    post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_POS_SETTLEMENT,
        effective_date=d3,
        amount_rial=6_000_000,
        financial_account=bank_acc,
        actor=acc_user,
    )
    draw_tx = post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_OWNER_DRAW,
        effective_date=d3,
        amount_rial=500_000,
        financial_account=cash_acc,
        method=CashTransaction.METHOD_CASH,
        actor=s6_env["manager"],
    )
    # Reverse owner draw (reversal check in reconciliation)
    reverse_cash_transaction(
        tx=draw_tx,
        effective_date=d4,
        reason="اصلاح برداشت مالک",
        actor=acc_user,
    )

    # 8. Stock count (P-15 shortage of 1 unit): 10 + 10 - 5 - 3 + 1 = 13 -> count 12
    post_stock_count(
        business=biz,
        effective_date=d4,
        lines=[StockCountLineInput(item=goods, counted_qty_milli=12_000)],
        actor=acc_user,
    )

    # 9. Manual Entry (non-control account)
    post_journal_entry(
        business=biz,
        effective_date=d4,
        description="سند هزینه آب و برق",
        lines=[
            JournalLineInput(account="6103", debit=400_000, description="قبض برق"),
            JournalLineInput(account="2103", credit=400_000, description="پرداختنی هزینه"),
        ],
        actor=acc_user,
        fiscal_year=fy,
        is_manual=True,
    )

    # Verify Reconciliation (Section 14.3)
    recon = control_reconciliation_report(fiscal_year=fy)
    assert recon["all_reconciled"] is True
    assert len(recon["items"]) == 6
    for item in recon["items"]:
        assert item.diff == 0, f"Control account {item.code} out of balance: {item}"
        assert item.is_reconciled is True
        assert len(item.contributing_entries) > 0

    # Verify Trial Balance at all 3 levels (1=Group, 2=General, 3=Subsidiary)
    for lvl in (Account.LEVEL_GROUP, Account.LEVEL_GENERAL, Account.LEVEL_SUBSIDIARY):
        tb = trial_balance_report(fiscal_year=fy, level=lvl, columns=6)
        assert tb["totals"]["opening_debit"] == tb["totals"]["opening_credit"]
        assert tb["totals"]["period_debit"] == tb["totals"]["period_credit"]
        assert tb["totals"]["ending_debit"] == tb["totals"]["ending_credit"]
        assert tb["totals"]["ending_debit"] > 0

    # Verify Party Reports agree with control accounts 1104 and 2101
    p_bal = party_balances_report(fiscal_year=fy)
    recon_map = {it.code: it for it in recon["items"]}
    assert p_bal["total_ar"] == recon_map["1104"].subledger_balance
    assert p_bal["total_ap"] == recon_map["2101"].subledger_balance

    # Chronological Party Statement is reproducible across runs
    stmt1 = party_statement_report(fiscal_year=fy, party=customer)
    stmt2 = party_statement_report(fiscal_year=fy, party=customer)
    assert [r["doc_number"] for r in stmt1["rows"]] == [r["doc_number"] for r in stmt2["rows"]]
    assert stmt1["ending_ar"] == next(r["ar_balance"] for r in p_bal["rows"] if r["party"].id == customer.id)

    # Open invoices, Unallocated advances (2,000,000 leftover from rcpt), Aging
    open_rep = open_invoices_report(fiscal_year=fy)
    assert open_rep["total_open_ar"] > 0
    assert open_rep["total_open_ap"] > 0

    adv_rep = unallocated_advances_report(fiscal_year=fy)
    assert adv_rep["total_customer_advance"] == 2_000_000

    aging = party_aging_report(fiscal_year=fy, as_of_date=d4)
    assert aging["ar_totals"]["total"] == open_rep["total_open_ar"]
    assert aging["ap_totals"]["total"] == open_rep["total_open_ap"]

    # Sales & Purchase, Inventory Status & Rebuild
    sp = sales_purchase_report(fiscal_year=fy)
    assert sp["summary"]["total_sales_discount"] == 500_000
    assert sp["summary"]["purchase_direct_cost"] == 500_000

    inv_rep = inventory_status_report(fiscal_year=fy)
    assert inv_rep["total_value_rial"] == recon_map["1106"].subledger_balance

    rebuild = inventory_rebuild_report(fiscal_year=fy)
    assert rebuild["all_matched"] is True

    cb_rep = cash_bank_summary_report(fiscal_year=fy)
    assert cb_rep["any_negative"] is False
    assert len(cb_rep["transfers"]) == 1
    assert cb_rep["total_in_transit"] == 300_000

    # Management Reports (Gross Profit, Simple P&L, Balance Sheet)
    gp = gross_profit_report(fiscal_year=fy)
    assert gp["unofficial_banner"] == "گزارش مدیریتی داخلی — غیرمالیاتی"
    assert gp["has_provisional_profit_warning"] is False
    assert gp["total_net_sales"] > 0

    inc = simple_income_statement_report(fiscal_year=fy)
    assert inc["unofficial_banner"] == "گزارش مدیریتی داخلی — غیرمالیاتی"
    bs = simple_balance_sheet_report(fiscal_year=fy, as_of_date=d4)
    assert bs["is_balanced"] is True
    assert bs["total_assets"] == bs["total_liabilities_and_equity"]


@pytest.mark.django_db
def test_t22_staged_import_formula_neutralization_and_duplicate_hash(s6_env):
    """T-22: Staged CSV/XLSX import (Persian digits, Jalali, dupes, unit check, =SUM formula neutralization, SHA-256 rejection)."""
    biz = s6_env["business"]
    acc = s6_env["accountant"]

    # 1. Invalid CSV (duplicate code + bad unit conversion) -> preview catches errors, ZERO DB side effects
    bad_csv = (
        "code,name,item_type,default_sale_price,alt_unit,alt_factor\n"
        "301,ماوس بی‌سیم,goods,۴۵۰٬۰۰۰,جعبه,0\n"
        "301,ماوس تکراری,goods,450000,,\n"
    ).encode("utf-8-sig")

    initial_item_count = Item.objects.filter(business=biz).count()
    bad_batch = stage_import_file(
        business=biz,
        import_type=ImportBatch.TYPE_ITEMS,
        file_name="bad_items.csv",
        file_bytes=bad_csv,
        actor=acc,
    )
    assert bad_batch.status == ImportBatch.STATUS_STAGED
    assert bad_batch.preview_summary["error_count"] >= 2
    assert bad_batch.preview_summary["can_commit"] is False
    assert Item.objects.filter(business=biz).count() == initial_item_count

    with pytest.raises(ValidationError):
        commit_import_batch(batch=bad_batch, actor=acc)
    assert Item.objects.filter(business=biz).count() == initial_item_count

    # 2. Valid XLSX with Persian digits AND formula cell "=SUM(A1:A2)" -> ZERO DB side effects on stage
    wb = Workbook()
    ws = wb.active
    ws.append(["کد", "نام", "نوع", "قیمت فروش", "واحد پایه", "واحد فرعی", "ضریب تبدیل"])
    ws.append(["۳۰۲", "=SUM(A1:A2)", "کالا", "۱٬۲۵۰٬۰۰۰", "عدد", "کارتن", "۱۰"])
    ws.append(["۳۰۳", "+DROP_TABLE", "خدمت", "۵۰۰٬۰۰۰", "ساعت", "", ""])
    xlsx_buf = io.BytesIO()
    wb.save(xlsx_buf)
    xlsx_bytes = xlsx_buf.getvalue()

    staged_xlsx = stage_import_file(
        business=biz,
        import_type=ImportBatch.TYPE_ITEMS,
        file_name="formula_items.xlsx",
        file_bytes=xlsx_bytes,
        actor=acc,
    )
    assert staged_xlsx.status == ImportBatch.STATUS_STAGED
    assert staged_xlsx.preview_summary["can_commit"] is True
    assert staged_xlsx.preview_summary["warning_count"] >= 2
    assert any(fc["value"] == "=SUM(A1:A2)" for fc in staged_xlsx.preview_summary["formula_cells"])
    # Still ZERO items added before commit!
    assert Item.objects.filter(business=biz, code="302").exists() is False

    # 3. Commit staged XLSX
    committed = commit_import_batch(batch=staged_xlsx, actor=acc)
    assert committed.status == ImportBatch.STATUS_COMMITTED
    item_302 = Item.objects.get(business=biz, code="302")
    assert item_302.name == "=SUM(A1:A2)"
    assert item_302.default_sale_price == 1_250_000
    assert item_302.unit_conversions.filter(unit_name="کارتن", factor_milli=10_000).exists()

    # 4. Formula neutralization check on export
    assert sanitize_spreadsheet_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert sanitize_spreadsheet_cell("+cmd") == "'+cmd"
    assert sanitize_spreadsheet_cell("-100+200") == "'-100+200"
    assert sanitize_spreadsheet_cell("@RISK") == "'@RISK"
    assert sanitize_spreadsheet_cell("\t=1+1") == "'\t=1+1"
    assert sanitize_spreadsheet_cell("\r=1+1") == "'\r=1+1"
    assert sanitize_spreadsheet_cell("عادی") == "عادی"

    exported_csv = export_table_csv(
        headers=["code", "name"],
        rows=[[item_302.code, item_302.name]],
    ).decode("utf-8-sig")
    assert "'=SUM(A1:A2)" in exported_csv

    # 5. Duplicate SHA-256 re-upload must be rejected with AuditEvent
    with pytest.raises(ValidationError, match="SHA-256"):
        stage_import_file(
            business=biz,
            import_type=ImportBatch.TYPE_ITEMS,
            file_name="duplicate_formula_items.xlsx",
            file_bytes=xlsx_bytes,
            actor=acc,
        )
    assert AuditEvent.objects.filter(
        business=biz,
        event_type="import_duplicate_hash_rejected",
        status=AuditEvent.STATUS_REJECTED,
    ).exists()

    # 6. Staged Opening Balance CSV with Jalali date & Persian digits
    ob_csv = (
        "تاریخ,نوع ردیف,مرجع,ماهیت,مبلغ,تعداد,کد حساب,شرح\n"
        "۱۴۰۴/۰۱/۰۲,صندوق/بانک,صندوق اصلی,بدهکار,۵٬۰۰۰٬۰۰۰,,,نقدی اول دوره\n"
    ).encode("utf-8-sig")
    ob_batch = stage_import_file(
        business=biz,
        import_type=ImportBatch.TYPE_OPENING_BALANCE,
        file_name="opening.csv",
        file_bytes=ob_csv,
        actor=acc,
    )
    assert ob_batch.preview_summary["can_commit"] is True
    ob_committed = commit_import_batch(batch=ob_batch, actor=acc)
    assert ob_committed.status == ImportBatch.STATUS_COMMITTED


@pytest.mark.django_db
def test_operator_blocked_403_from_profit_cost_and_portable_export(client, s6_env):
    """Operator must receive 403 + AuditEvent on Gross Profit/Cost reports and Portable Export."""
    op = s6_env["operator"]
    biz = s6_env["business"]
    client.force_login(op)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    # Allowed read-only views
    assert client.get(reverse("reporting:hub"), follow=True).status_code == 200
    dash_resp = client.get(reverse("reporting:dashboard"), follow=True)
    assert dash_resp.status_code == 200
    assert "سود ناخالص:" not in dash_resp.content.decode("utf-8")

    assert client.get(reverse("reporting:parties")).status_code == 200
    assert client.get(reverse("reporting:sales_purchase")).status_code == 200
    assert client.get(reverse("reporting:reconciliation")).status_code == 200

    # Strictly forbidden views -> 403 + AuditEvent
    mgmt_resp = client.get(reverse("reporting:management"))
    assert mgmt_resp.status_code == 403

    export_resp = client.get(reverse("reporting:portable_export"))
    assert export_resp.status_code == 403

    rejected_count = AuditEvent.objects.filter(
        business=biz,
        actor=op,
        event_type="permission_denied",
        status=AuditEvent.STATUS_REJECTED,
    ).count()
    assert rejected_count >= 2


@pytest.mark.django_db
def test_provisional_profit_warning_on_uncovered_negative_stock(client, s6_env):
    """Gross profit report must raise provisional warning when uncovered negative stock exists."""
    biz = s6_env["business"]
    fy = s6_env["fy"]
    acc = s6_env["accountant"]
    customer = s6_env["customer"]
    goods = s6_env["item_goods"]

    biz.negative_inventory_policy = Business.NEG_INV_ALLOW
    biz.save(update_fields=["negative_inventory_policy"])

    post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1404/01/10"),
        party=customer,
        lines=[InvoiceLineInput(item=goods, qty_milli=2_000, unit_price_rial=1_500_000)],
        confirm_warnings=True,
        actor=acc,
    )

    gp = gross_profit_report(fiscal_year=fy)
    assert gp["has_provisional_profit_warning"] is True
    assert "موقت" in gp["provisional_warning_message"]

    neg = negative_provisional_stock_report(fiscal_year=fy)
    assert neg["has_negative_or_provisional"] is True
    assert len(neg["negative_balances"]) == 1

    client.force_login(acc)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()
    resp = client.get(reverse("reporting:management"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "موقت" in html
    assert "گزارش مدیریتی داخلی — غیرمالیاتی" in html


@pytest.mark.django_db
def test_portable_export_zip_contents_and_ui_smoke(client, s6_env):
    """Manager downloads full Portable Export ZIP (manifest + RESTORE.md + JSON + sanitized CSV) & UI RTL views."""
    mgr = s6_env["manager"]
    biz = s6_env["business"]
    customer = s6_env["customer"]

    # Add a party with formula name to verify ZIP CSV neutralization
    create_party(
        business=biz,
        name="=HYPERLINK(\"http://bad\")",
        is_customer=True,
        is_vendor=False,
        actor=mgr,
    )
    inv = post_invoice(
        business=biz,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=jalali_to_gregorian("1404/01/12"),
        party=customer,
        lines=[InvoiceLineInput(item=s6_env["item_svc"], qty_milli=1_000, unit_price_rial=500_000)],
        actor=mgr,
    )

    client.force_login(mgr)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    for url_name in (
        "reporting:hub",
        "reporting:dashboard",
        "reporting:parties",
        "reporting:sales_purchase",
        "reporting:inventory",
        "reporting:cash_bank",
        "reporting:management",
        "reporting:reconciliation",
        "reporting:imports",
        "reporting:portable_export",
    ):
        r = client.get(reverse(url_name), follow=True)
        assert r.status_code == 200, f"{url_name} returned {r.status_code}"
        assert 'dir="rtl"' in r.content.decode("utf-8")

    # Verify printable invoice disclaimer label (Section 14.2)
    print_resp = client.get(reverse("commerce:invoice_print", args=[inv.id]))
    assert print_resp.status_code == 200
    assert "صورتحساب داخلی — غیرمالیاتی" in print_resp.content.decode("utf-8")

    # Download ZIP via POST
    zip_resp = client.post(reverse("reporting:portable_export"))
    assert zip_resp.status_code == 200
    assert zip_resp["Content-Type"] == "application/zip"

    with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "RESTORE.md" in names
        assert "json/business_bundle.json" in names
        assert "csv/parties.csv" in names
        assert "csv/invoices.csv" in names

        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["schema_version"]
        assert manifest["business_id"] == biz.id

        parties_csv = zf.read("csv/parties.csv").decode("utf-8-sig")
        assert "'=HYPERLINK" in parties_csv

    assert AuditEvent.objects.filter(
        business=biz,
        actor=mgr,
        event_type="full_export_created",
        status=AuditEvent.STATUS_SUCCESS,
    ).exists()

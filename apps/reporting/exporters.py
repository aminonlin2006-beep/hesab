"""Safe CSV/XLSX exporters with formula-injection protection & Full Portable Export ZIP (Section 15.3)."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from typing import Any, Iterable, Sequence

from openpyxl import Workbook

from apps.commerce.models import Invoice, InvoiceLine, OpeningPartyBalance, Party
from apps.core.models import AuditEvent, Business, User
from apps.core.permissions import (
    PERM_FULL_EXPORT,
    PERM_VIEW_PROFIT_COST,
    PERM_VIEW_REPORTS,
)
from apps.core.services import record_audit_event, require_business_permission
from apps.core.types import now_tehran
from apps.inventory.models import (
    Item,
    StockBalance,
    StockCount,
    StockCountLine,
    StockMovement,
    UnitConversion,
    Warehouse,
)
from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine
from apps.treasury.models import (
    Allocation,
    CashMovement,
    CashTransaction,
    FinancialAccount,
    OpeningBatch,
    OpeningBatchLine,
)

FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")
EXPORT_SCHEMA_VERSION = "hesabb-export-v4.1"


def sanitize_spreadsheet_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula injection by prefixing single quote on risky strings (Section 15.3)."""
    if value is None:
        return ""
    if isinstance(value, str):
        if value and (value[0] in FORMULA_PREFIXES or value.lstrip(" ")[0:1] in ("=", "+", "-", "@")):
            return f"'{value}"
        return value
    return value


def sanitize_header(text: str) -> str:
    return str(sanitize_spreadsheet_cell(str(text)))


def export_table_csv(
    *,
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
) -> bytes:
    """Serialize headers & rows to UTF-8 BOM CSV with formula neutralization."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([sanitize_header(h) for h in headers])
    for row in rows:
        writer.writerow([sanitize_spreadsheet_cell(cell) for cell in row])
    return buf.getvalue().encode("utf-8-sig")


def export_table_xlsx(
    *,
    sheet_name: str,
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
) -> bytes:
    """Serialize headers & rows to .xlsx workbook with formula neutralization."""
    wb = Workbook()
    ws = wb.active
    ws.title = (sheet_name or "Report")[:31]
    ws.views.sheetView[0].rightToLeft = True
    ws.append([sanitize_header(h) for h in headers])
    for row in rows:
        sanitized = []
        for cell in row:
            val = sanitize_spreadsheet_cell(cell)
            if isinstance(val, str):
                sanitized.append(val)
            else:
                sanitized.append(val)
        ws.append(sanitized)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_report_bytes(
    *,
    business: Business,
    actor: User,
    report_key: str,
    file_format: str,
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    requires_profit_perm: bool = False,
    ip_address: str | None = None,
) -> tuple[bytes, str, str]:
    """Permission-checked report exporter recording an AuditEvent."""
    require_business_permission(
        actor,
        business,
        PERM_VIEW_REPORTS,
        resource_type="ReportExport",
        resource_id=report_key,
        ip_address=ip_address,
        action_label=f"export_{report_key}",
    )
    if requires_profit_perm:
        require_business_permission(
            actor,
            business,
            PERM_VIEW_PROFIT_COST,
            resource_type="ReportExport",
            resource_id=report_key,
            ip_address=ip_address,
            action_label=f"export_profit_{report_key}",
        )

    fmt = (file_format or "csv").lower().strip()
    if fmt == "xlsx":
        payload = export_table_xlsx(sheet_name=report_key, headers=headers, rows=rows)
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
    else:
        payload = export_table_csv(headers=headers, rows=rows)
        content_type = "text/csv; charset=utf-8"
        ext = "csv"

    record_audit_event(
        event_type="report_exported",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=actor,
        resource_type="ReportExport",
        resource_id=report_key,
        details={"format": ext, "row_count": len(rows)},
        ip_address=ip_address,
    )
    return payload, content_type, ext


def build_portable_export_zip(
    *,
    business: Business,
    actor: User,
    ip_address: str | None = None,
) -> bytes:
    """Build complete Business portable backup ZIP (manifest + RESTORE.md + JSON + sanitized CSVs)."""
    require_business_permission(
        actor,
        business,
        PERM_FULL_EXPORT,
        resource_type="PortableExport",
        resource_id=str(business.pk),
        ip_address=ip_address,
        action_label="full_portable_export",
    )

    exported_at = now_tehran().isoformat()

    fiscal_years = list(
        FiscalYear.objects.filter(business=business).order_by("start_date").values(
            "id", "name", "start_date", "end_date", "status", "closing_entry_id", "opening_entry_id"
        )
    )
    accounts = list(
        Account.objects.filter(business=business).order_by("code").values(
            "id", "code", "name", "level", "parent_id", "normal_balance",
            "is_postable", "control_dimension_type", "is_system", "is_active"
        )
    )
    parties = list(
        Party.objects.filter(business=business).order_by("id").values(
            "id", "name", "is_customer", "is_vendor", "is_system", "phone",
            "addresses", "payment_terms", "group_name", "is_active", "merged_into_id"
        )
    )
    warehouses = list(
        Warehouse.objects.filter(business=business).order_by("id").values(
            "id", "name", "is_active", "is_default"
        )
    )
    items = list(
        Item.objects.filter(business=business).order_by("code").values(
            "id", "item_type", "code", "barcode", "name", "base_unit",
            "is_integer_only", "default_sale_price", "revenue_account_id",
            "negative_stock_policy", "is_active"
        )
    )
    unit_conversions = list(
        UnitConversion.objects.filter(item__business=business).order_by("id").values(
            "id", "item_id", "unit_name", "factor_milli"
        )
    )
    stock_balances = list(
        StockBalance.objects.filter(business=business).order_by("id").values(
            "id", "item_id", "warehouse_id", "qty_milli", "value_rial",
            "last_purchase_unit_cost", "uncovered_negative_qty_milli",
            "uncovered_negative_value_rial"
        )
    )
    stock_movements = list(
        StockMovement.objects.filter(business=business).order_by("id").values(
            "id", "item_id", "warehouse_id", "effective_date", "movement_type",
            "direction", "qty_milli", "value_rial", "post_qty_milli",
            "post_value_rial", "is_provisional", "source_type", "source_id",
            "source_line_id"
        )
    )
    stock_counts = list(
        StockCount.objects.filter(business=business).order_by("id").values(
            "id", "fiscal_year_id", "warehouse_id", "number", "effective_date",
            "status", "description", "journal_entry_id"
        )
    )
    stock_count_lines = list(
        StockCountLine.objects.filter(stock_count__business=business).order_by("id").values(
            "id", "stock_count_id", "line_no", "item_id", "system_qty_milli",
            "counted_qty_milli", "diff_qty_milli", "unit_valuation_rial", "movement_value_rial"
        )
    )
    from apps.inventory.models import StockTransfer, StockTransferLine

    stock_transfers = list(
        StockTransfer.objects.filter(business=business).order_by("id").values(
            "id", "fiscal_year_id", "number", "effective_date", "from_warehouse_id",
            "to_warehouse_id", "status", "reversal_date", "description"
        )
    )
    stock_transfer_lines = list(
        StockTransferLine.objects.filter(transfer__business=business).order_by("id").values(
            "id", "transfer_id", "line_no", "item_id", "qty_milli", "value_rial"
        )
    )
    invoices = list(
        Invoice.objects.filter(business=business).order_by("id").values(
            "id", "fiscal_year_id", "warehouse_id", "invoice_type", "status",
            "number", "effective_date", "party_id", "party_snapshot",
            "reference_invoice_id", "invoice_discount_rial", "direct_cost_rial",
            "refunded_direct_cost_rial", "gross_total_rial", "net_total_rial",
            "total_cost_rial", "is_provisional_cost", "description", "journal_entry_id"
        )
    )
    invoice_lines = list(
        InvoiceLine.objects.filter(invoice__business=business).order_by("id").values(
            "id", "invoice_id", "line_no", "item_id", "expense_account_id",
            "qty_milli", "unit_price_rial", "gross_amount_rial",
            "line_discount_rial", "allocated_invoice_discount_rial",
            "allocated_direct_cost_rial", "net_amount_rial", "total_cost_rial",
            "is_provisional_cost", "provisional_uncovered_qty_milli",
            "reference_line_id", "description"
        )
    )
    opening_party_balances = list(
        OpeningPartyBalance.objects.filter(business=business).order_by("id").values(
            "id", "party_id", "account_code", "direction", "amount_rial",
            "effective_date", "status", "opening_batch_id"
        )
    )
    financial_accounts = list(
        FinancialAccount.objects.filter(business=business).order_by("id").values(
            "id", "account_type", "name", "account_number",
            "negative_balance_policy", "is_active"
        )
    )
    cash_transactions = list(
        CashTransaction.objects.filter(business=business).order_by("id").values(
            "id", "fiscal_year_id", "tx_type", "status", "number", "effective_date",
            "amount_rial", "fee_rial", "free_direction", "method",
            "financial_account_id", "destination_financial_account_id",
            "party_id", "contra_account_id", "description", "journal_entry_id"
        )
    )
    cash_movements = list(
        CashMovement.objects.filter(business=business).order_by("id").values(
            "id", "financial_account_id", "bucket", "effective_date",
            "direction", "amount_rial", "method", "source_type", "source_id", "source_line_id"
        )
    )
    allocations = list(
        Allocation.objects.filter(business=business).order_by("id").values(
            "id", "source_type", "source_id", "target_type", "target_id",
            "amount_rial", "status", "released_at", "release_reason"
        )
    )
    opening_batches = list(
        OpeningBatch.objects.filter(business=business).order_by("id").values(
            "id", "fiscal_year_id", "effective_date", "description", "status",
            "journal_entry_id", "equity_account_code"
        )
    )
    opening_batch_lines = list(
        OpeningBatchLine.objects.filter(batch__business=business).order_by("id").values(
            "id", "batch_id", "line_no", "line_kind", "financial_account_id",
            "party_id", "party_account_code", "item_id", "warehouse_id",
            "qty_milli", "account_id", "direction", "amount_rial", "description"
        )
    )
    journal_entries = list(
        JournalEntry.objects.filter(business=business).order_by("id").values(
            "id", "fiscal_year_id", "number", "effective_date", "status",
            "source_type", "source_id", "entry_role", "rule_code", "generation",
            "posting_rule_version", "description", "reversed_entry_id"
        )
    )
    journal_lines = list(
        JournalLine.objects.filter(journal_entry__business=business).order_by("id").values(
            "id", "journal_entry_id", "line_no", "account_id", "debit", "credit",
            "description", "dimension_type", "dimension_id", "rule_code"
        )
    )

    from apps.treasury.models import CashCount, Cheque, ChequeEvent

    cheques = list(
        Cheque.objects.filter(business=business).order_by("id").values(
            "id", "fiscal_year_id", "kind", "number", "serial", "sayad_id", "bank_name", "issue_date",
            "due_date", "amount_rial", "party_id", "financial_account_id", "endorsee_id", "status", "description"
        )
    )
    cheque_events = list(
        ChequeEvent.objects.filter(business=business).order_by("id").values(
            "id", "cheque_id", "event_type", "effective_date", "from_status", "to_status", "financial_account_id",
            "ar_party_id", "ar_delta", "ap_party_id", "ap_delta", "status", "reversal_date", "journal_entry_id",
            "description"
        )
    )
    cash_counts = list(
        CashCount.objects.filter(business=business).order_by("id").values(
            "id", "fiscal_year_id", "financial_account_id", "count_date", "system_balance_rial", "counted_rial",
            "difference_rial", "cash_tx_id", "status", "note"
        )
    )

    bundle = {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "exported_at": exported_at,
        "business": {
            "id": business.id,
            "name": business.name,
            "display_currency": business.display_currency,
            "base_currency": "IRR",
            "lock_date": str(business.lock_date) if business.lock_date else None,
            "negative_inventory_policy": business.negative_inventory_policy,
            "pos_settlement_account_code": business.pos_settlement_account_code,
            "default_opening_account_code": business.default_opening_account_code,
            "default_closing_equity_account_code": business.default_closing_equity_account_code,
            "operator_discount_cap_pct": business.operator_discount_cap_pct,
        },
        "fiscal_years": fiscal_years,
        "accounts": accounts,
        "parties": parties,
        "warehouses": warehouses,
        "items": items,
        "unit_conversions": unit_conversions,
        "stock_balances": stock_balances,
        "stock_movements": stock_movements,
        "stock_counts": stock_counts,
        "stock_count_lines": stock_count_lines,
        "stock_transfers": stock_transfers,
        "stock_transfer_lines": stock_transfer_lines,
        "invoices": invoices,
        "invoice_lines": invoice_lines,
        "opening_party_balances": opening_party_balances,
        "financial_accounts": financial_accounts,
        "cash_transactions": cash_transactions,
        "cash_movements": cash_movements,
        "allocations": allocations,
        "opening_batches": opening_batches,
        "opening_batch_lines": opening_batch_lines,
        "journal_entries": journal_entries,
        "journal_lines": journal_lines,
        "cheques": cheques,
        "cheque_events": cheque_events,
        "cash_counts": cash_counts,
    }

    csv_files: dict[str, bytes] = {
        "csv/accounts.csv": export_table_csv(
            headers=["id", "code", "name", "level", "normal_balance", "is_postable", "is_active"],
            rows=[
                [a["id"], a["code"], a["name"], a["level"], a["normal_balance"], a["is_postable"], a["is_active"]]
                for a in accounts
            ],
        ),
        "csv/parties.csv": export_table_csv(
            headers=["id", "name", "is_customer", "is_vendor", "phone", "group_name", "payment_terms", "is_active"],
            rows=[
                [p["id"], p["name"], p["is_customer"], p["is_vendor"], p["phone"], p["group_name"], p["payment_terms"], p["is_active"]]
                for p in parties
            ],
        ),
        "csv/items.csv": export_table_csv(
            headers=["id", "item_type", "code", "name", "base_unit", "is_integer_only", "default_sale_price", "barcode", "is_active"],
            rows=[
                [i["id"], i["item_type"], i["code"], i["name"], i["base_unit"], i["is_integer_only"], i["default_sale_price"], i["barcode"], i["is_active"]]
                for i in items
            ],
        ),
        "csv/stock_balances.csv": export_table_csv(
            headers=["id", "item_id", "warehouse_id", "qty_milli", "value_rial", "uncovered_negative_qty_milli"],
            rows=[
                [sb["id"], sb["item_id"], sb["warehouse_id"], sb["qty_milli"], sb["value_rial"], sb["uncovered_negative_qty_milli"]]
                for sb in stock_balances
            ],
        ),
        "csv/invoices.csv": export_table_csv(
            headers=["id", "fiscal_year_id", "invoice_type", "status", "number", "effective_date", "party_id", "net_total_rial", "total_cost_rial", "description"],
            rows=[
                [inv["id"], inv["fiscal_year_id"], inv["invoice_type"], inv["status"], inv["number"], str(inv["effective_date"]), inv["party_id"], inv["net_total_rial"], inv["total_cost_rial"], inv["description"]]
                for inv in invoices
            ],
        ),
        "csv/cash_transactions.csv": export_table_csv(
            headers=["id", "fiscal_year_id", "tx_type", "status", "number", "effective_date", "amount_rial", "fee_rial", "party_id", "description"],
            rows=[
                [tx["id"], tx["fiscal_year_id"], tx["tx_type"], tx["status"], tx["number"], str(tx["effective_date"]), tx["amount_rial"], tx["fee_rial"], tx["party_id"], tx["description"]]
                for tx in cash_transactions
            ],
        ),
        "csv/journal_entries.csv": export_table_csv(
            headers=["id", "fiscal_year_id", "number", "effective_date", "status", "entry_role", "rule_code", "description"],
            rows=[
                [je["id"], je["fiscal_year_id"], je["number"], str(je["effective_date"]), je["status"], je["entry_role"], je["rule_code"], je["description"]]
                for je in journal_entries
            ],
        ),
    }

    counts = {
        "fiscal_years": len(fiscal_years),
        "accounts": len(accounts),
        "parties": len(parties),
        "items": len(items),
        "invoices": len(invoices),
        "cash_transactions": len(cash_transactions),
        "journal_entries": len(journal_entries),
        "stock_movements": len(stock_movements),
    }

    all_files = ["manifest.json", "RESTORE.md", "json/business_bundle.json", *sorted(csv_files.keys())]
    manifest = {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "exported_at": exported_at,
        "exported_by": actor.username,
        "business_id": business.id,
        "business_name": business.name,
        "counts": counts,
        "files": all_files,
    }

    restore_md = f"""# راهنمای بازیابی خروجی قابل حمل حساب (Hesabb Portable Export)

- **نسخه اسکیما (`schema_version`)**: `{EXPORT_SCHEMA_VERSION}`
- **نام کسب‌وکار**: {business.name}
- **تاریخ ایجاد نسخه پشتیبان**: {exported_at}
- **واحد پایه مبالغ در فایل‌ها**: ریال صحیح (`BIGINT` بدون اعشار)
- **واحد پایه مقادیر کالا**: هزارم واحد پایه (`qty_milli = qty * 1000`)

## ساختار فایل‌ها
1. `manifest.json`: شناسنامه نسخه پشتیبان، تعداد رکوردها و فهرست فایل‌ها.
2. `json/business_bundle.json`: همهٔ داده‌های کسب‌وکار: جدول حساب‌ها، اشخاص، کالاها، موجودی‌ها، فاکتورها، دریافت و پرداخت‌ها، تسویه‌ها و اسناد حسابداری.
3. `csv/*.csv`: فایل‌های جدولی CSV (با کدگذاری UTF-8 BOM و محافظت‌شده در برابر تزریق فرمول اکسل).

## گام‌های بازیابی / مهاجرت
1. کسب‌وکار و سال مالی را از روی `fiscal_years` بازآفرینی کنید.
2. جدول حساب‌ها (`accounts`) را به ترتیب `level` (`1 -> 2 -> 3`) و حفظ روابط `parent_id` وارد کنید.
3. اطلاعات پایه (`parties`, `warehouses`, `items`, `unit_conversions`, `financial_accounts`) را بازیابی کنید.
4. برای شروع در یک محیط جدید بدون انتقال کل تاریخچه، از جدول‌های `opening_batches` / `parties.csv` / `items.csv` در بخش **ورود امن داده‌ها** استفاده کنید.
"""

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("RESTORE.md", restore_md.encode("utf-8"))
        zf.writestr(
            "json/business_bundle.json",
            json.dumps(bundle, ensure_ascii=False, indent=2, default=str),
        )
        for path, data in csv_files.items():
            zf.writestr(path, data)

    record_audit_event(
        event_type="full_export_created",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=actor,
        resource_type="PortableExport",
        resource_id=str(business.pk),
        details={"schema_version": EXPORT_SCHEMA_VERSION, "counts": counts},
        ip_address=ip_address,
    )
    return zip_buf.getvalue()

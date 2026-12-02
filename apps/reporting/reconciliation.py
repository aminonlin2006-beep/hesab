"""Section 14.3 control-account reconciliation helper with Stage 7 multi-year continuity."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from django.db.models import Sum

from apps.commerce.models import Invoice, OpeningPartyBalance
from apps.core.types import now_tehran
from apps.inventory.models import StockMovement
from apps.ledger.models import FiscalYear, JournalEntry, JournalLine
from apps.treasury.models import CashMovement, CashTransaction, FinancialAccount

FINALIZED_STATUSES = (JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED)


@dataclass(frozen=True)
class ReconciliationItem:
    code: str
    name: str
    ledger_balance: int
    subledger_balance: int
    diff: int
    is_reconciled: bool
    contributing_entries: tuple[dict[str, Any], ...] = field(default_factory=tuple)


def is_opening_not_posted(fiscal_year: FiscalYear) -> bool:
    """True when a prior fiscal year exists and P-20 opening entry has not been posted yet."""
    opening_id = (
        FiscalYear.objects.filter(pk=fiscal_year.pk)
        .values_list("opening_entry_id", flat=True)
        .first()
    )
    if opening_id is not None:
        return False
    return FiscalYear.objects.filter(
        business=fiscal_year.business,
        end_date__lt=fiscal_year.start_date,
    ).exists()


def _ledger_account_net_debit(fiscal_year: FiscalYear, code: str) -> int:
    """Net GL debit within fiscal_year, chaining prior ending balances ONLY while P-20 is unposted."""
    agg = JournalLine.objects.filter(
        journal_entry__business=fiscal_year.business,
        journal_entry__fiscal_year=fiscal_year,
        journal_entry__status__in=FINALIZED_STATUSES,
        account__code=code,
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    own_net = int(agg["d"] or 0) - int(agg["c"] or 0)

    opening_id = (
        FiscalYear.objects.filter(pk=fiscal_year.pk)
        .values_list("opening_entry_id", flat=True)
        .first()
    )
    if opening_id is None:
        prev_fy = (
            FiscalYear.objects.filter(
                business=fiscal_year.business,
                end_date__lt=fiscal_year.start_date,
            )
            .order_by("-end_date")
            .first()
        )
        if prev_fy is not None:
            own_net += _ledger_account_net_debit(prev_fy, code)

    return own_net


def _cash_movement_net(
    fiscal_year: FiscalYear, *, bucket: str, account_type: str | None = None
) -> int:
    qs = CashMovement.objects.filter(
        business=fiscal_year.business,
        bucket=bucket,
        effective_date__lte=fiscal_year.end_date,
    )
    if account_type is not None:
        qs = qs.filter(financial_account__account_type=account_type)
    in_sum = qs.filter(direction=CashMovement.DIR_IN).aggregate(s=Sum("amount_rial"))["s"] or 0
    out_sum = qs.filter(direction=CashMovement.DIR_OUT).aggregate(s=Sum("amount_rial"))["s"] or 0
    return int(in_sum) - int(out_sum)


def _recent_contributing_entries(
    fiscal_year: FiscalYear, code: str, *, limit: int = 25
) -> tuple[dict[str, Any], ...]:
    lines = (
        JournalLine.objects.filter(
            journal_entry__business=fiscal_year.business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=FINALIZED_STATUSES,
            account__code=code,
        )
        .select_related("journal_entry")
        .order_by("-journal_entry__effective_date", "-journal_entry__number", "-id")[:limit]
    )
    return tuple(
        {
            "entry_id": ln.journal_entry_id,
            "entry_number": ln.journal_entry.number,
            "effective_date": ln.journal_entry.effective_date,
            "rule_code": ln.rule_code or ln.journal_entry.rule_code,
            "source_type": ln.journal_entry.source_type,
            "description": ln.description or ln.journal_entry.description,
            "debit": ln.debit,
            "credit": ln.credit,
        }
        for ln in lines
    )


def control_reconciliation_report(*, fiscal_year: FiscalYear) -> dict[str, Any]:
    """Reconcile GL control accounts (1101, 1102, 1103, 1104, 1106, 2101) against continuous subledgers."""
    business = fiscal_year.business
    opening_not_posted = is_opening_not_posted(fiscal_year)

    gl_1101 = _ledger_account_net_debit(fiscal_year, "1101")
    sub_1101 = _cash_movement_net(
        fiscal_year, bucket=CashMovement.BUCKET_SETTLED, account_type=FinancialAccount.TYPE_CASH
    )

    gl_1102 = _ledger_account_net_debit(fiscal_year, "1102")
    sub_1102 = _cash_movement_net(
        fiscal_year, bucket=CashMovement.BUCKET_SETTLED, account_type=FinancialAccount.TYPE_BANK
    )

    gl_1103 = _ledger_account_net_debit(fiscal_year, "1103")
    sub_1103 = _cash_movement_net(
        fiscal_year, bucket=CashMovement.BUCKET_IN_TRANSIT
    )

    # 1104: Continuous Commercial AR (debit-normal) up to fiscal_year.end_date
    gl_1104 = _ledger_account_net_debit(fiscal_year, "1104")
    ar_qs = OpeningPartyBalance.objects.filter(
        business=business,
        account_code=OpeningPartyBalance.ACC_AR,
        status=OpeningPartyBalance.STATUS_POSTED,
        effective_date__lte=fiscal_year.end_date,
    )
    ar_dr = ar_qs.filter(direction=OpeningPartyBalance.DIR_DEBIT).aggregate(s=Sum("amount_rial"))["s"] or 0
    ar_cr = ar_qs.filter(direction=OpeningPartyBalance.DIR_CREDIT).aggregate(s=Sum("amount_rial"))["s"] or 0
    sales_total = (
        Invoice.objects.filter(
            business=business,
            invoice_type=Invoice.TYPE_SALES,
            status=Invoice.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    sales_ret_total = (
        Invoice.objects.filter(
            business=business,
            invoice_type=Invoice.TYPE_SALES_RETURN,
            status=Invoice.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    receipts_total = (
        CashTransaction.objects.filter(
            business=business,
            tx_type=CashTransaction.TX_RECEIPT,
            status=CashTransaction.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    cust_refunds_total = (
        CashTransaction.objects.filter(
            business=business,
            tx_type=CashTransaction.TX_CUSTOMER_REFUND,
            status=CashTransaction.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    sub_1104 = (
        int(ar_dr)
        - int(ar_cr)
        + int(sales_total)
        - int(sales_ret_total)
        - int(receipts_total)
        + int(cust_refunds_total)
    )

    # 2101: Continuous Commercial AP (credit-normal) up to fiscal_year.end_date
    gl_2101 = -_ledger_account_net_debit(fiscal_year, "2101")
    ap_qs = OpeningPartyBalance.objects.filter(
        business=business,
        account_code=OpeningPartyBalance.ACC_AP,
        status=OpeningPartyBalance.STATUS_POSTED,
        effective_date__lte=fiscal_year.end_date,
    )
    ap_cr = ap_qs.filter(direction=OpeningPartyBalance.DIR_CREDIT).aggregate(s=Sum("amount_rial"))["s"] or 0
    ap_dr = ap_qs.filter(direction=OpeningPartyBalance.DIR_DEBIT).aggregate(s=Sum("amount_rial"))["s"] or 0
    purch_total = (
        Invoice.objects.filter(
            business=business,
            invoice_type=Invoice.TYPE_PURCHASE,
            status=Invoice.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    purch_ret_total = (
        Invoice.objects.filter(
            business=business,
            invoice_type=Invoice.TYPE_PURCHASE_RETURN,
            status=Invoice.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    accrued_party_total = (
        CashTransaction.objects.filter(
            business=business,
            tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
            party__isnull=False,
            status=CashTransaction.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    payments_total = (
        CashTransaction.objects.filter(
            business=business,
            tx_type=CashTransaction.TX_PAYMENT,
            status=CashTransaction.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    vendor_refunds_total = (
        CashTransaction.objects.filter(
            business=business,
            tx_type=CashTransaction.TX_VENDOR_REFUND,
            status=CashTransaction.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    sub_2101 = (
        int(ap_cr)
        - int(ap_dr)
        + int(purch_total)
        - int(purch_ret_total)
        + int(accrued_party_total)
        - int(payments_total)
        + int(vendor_refunds_total)
    )

    # 1106: Inventory subledger value up to fiscal_year.end_date from immutable StockMovement
    gl_1106 = _ledger_account_net_debit(fiscal_year, "1106")
    mv_qs = StockMovement.objects.filter(
        business=business, effective_date__lte=fiscal_year.end_date
    )
    inv_in = int(mv_qs.filter(direction=StockMovement.DIR_IN).aggregate(s=Sum("value_rial"))["s"] or 0)
    inv_out = int(mv_qs.filter(direction=StockMovement.DIR_OUT).aggregate(s=Sum("value_rial"))["s"] or 0)
    sub_1106 = inv_in - inv_out

    items = [
        ReconciliationItem(
            "1101",
            "صندوق",
            gl_1101,
            sub_1101,
            gl_1101 - sub_1101,
            gl_1101 == sub_1101,
            _recent_contributing_entries(fiscal_year, "1101"),
        ),
        ReconciliationItem(
            "1102",
            "بانک",
            gl_1102,
            sub_1102,
            gl_1102 - sub_1102,
            gl_1102 == sub_1102,
            _recent_contributing_entries(fiscal_year, "1102"),
        ),
        ReconciliationItem(
            "1103",
            "وجوه در راه",
            gl_1103,
            sub_1103,
            gl_1103 - sub_1103,
            gl_1103 == sub_1103,
            _recent_contributing_entries(fiscal_year, "1103"),
        ),
        ReconciliationItem(
            "1104",
            "حساب‌های دریافتنی تجاری",
            gl_1104,
            sub_1104,
            gl_1104 - sub_1104,
            gl_1104 == sub_1104,
            _recent_contributing_entries(fiscal_year, "1104"),
        ),
        ReconciliationItem(
            "1106",
            "موجودی کالا",
            gl_1106,
            sub_1106,
            gl_1106 - sub_1106,
            gl_1106 == sub_1106,
            _recent_contributing_entries(fiscal_year, "1106"),
        ),
        ReconciliationItem(
            "2101",
            "حساب‌های پرداختنی تجاری",
            gl_2101,
            sub_2101,
            gl_2101 - sub_2101,
            gl_2101 == sub_2101,
            _recent_contributing_entries(fiscal_year, "2101"),
        ),
    ]

    return {
        "fiscal_year": fiscal_year,
        "date_from": fiscal_year.start_date,
        "date_to": fiscal_year.end_date,
        "display_currency": business.display_currency,
        "status_scope": "اسناد قطعی و معکوس‌شده (بدون پیش‌نویس)",
        "generated_at": now_tehran(),
        "opening_not_posted": opening_not_posted,
        "items": items,
        "all_reconciled": all(it.is_reconciled for it in items),
    }

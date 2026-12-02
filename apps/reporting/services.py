"""Read-only Reporting & KPI services for Stage 6 (Section 14 & 19)."""

from __future__ import annotations

import datetime
from collections import defaultdict
from fractions import Fraction
from typing import Any

import jdatetime
from django.core.exceptions import ValidationError
from django.db.models import Q, Sum

from apps.commerce.models import Invoice, InvoiceLine, OpeningPartyBalance, Party
from apps.core.models import Business
from apps.core.types import now_tehran, round_half_up_abs, today_tehran
from apps.inventory.models import Item, StockBalance, StockMovement, Warehouse
from apps.inventory.services import compute_current_moving_avg_per_milli, rebuild_stock_balance
from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine
from apps.reporting.reconciliation import is_opening_not_posted
from apps.treasury.allocations import (
    get_invoice_open_balance,
    get_opening_balance_open_amount,
    get_source_remaining_capacity,
)
from apps.treasury.models import (
    CashMovement,
    CashTransaction,
    FinancialAccount,
    PartyAdjustment,
)
from apps.treasury.services import get_financial_account_balance

FINALIZED_ENTRY_STATUSES: tuple[str, ...] = (
    JournalEntry.STATUS_POSTED,
    JournalEntry.STATUS_REVERSED,
)

UNOFFICIAL_MANAGEMENT_BANNER = "گزارش مدیریتی داخلی — غیرمالیاتی"
STATUS_SCOPE_POSTED = "اسناد قطعی (بدون پیش‌نویس)"
STATUS_SCOPE_GL = "اسناد قطعی و معکوس‌شده (بدون پیش‌نویس)"

JALALI_MONTH_NAMES: dict[int, str] = {
    1: "فروردین",
    2: "اردیبهشت",
    3: "خرداد",
    4: "تیر",
    5: "مرداد",
    6: "شهریور",
    7: "مهر",
    8: "آبان",
    9: "آذر",
    10: "دی",
    11: "بهمن",
    12: "اسفند",
}


def _clamp_period_dates(
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> tuple[datetime.date, datetime.date]:
    start = date_from or fiscal_year.start_date
    end = date_to or fiscal_year.end_date
    if start < fiscal_year.start_date or end > fiscal_year.end_date:
        raise ValidationError("بازه گزارش باید درون سال مالی انتخاب‌شده باشد.")
    if start > end:
        raise ValidationError("تاریخ شروع نمی‌تواند پس از تاریخ پایان باشد.")
    return start, end


def _report_meta(
    fiscal_year: FiscalYear,
    *,
    date_from: datetime.date,
    date_to: datetime.date,
    status_scope: str = STATUS_SCOPE_POSTED,
    unofficial: bool = False,
) -> dict[str, Any]:
    opening_missing = is_opening_not_posted(fiscal_year)
    return {
        "fiscal_year": fiscal_year,
        "date_from": date_from,
        "date_to": date_to,
        "display_currency": fiscal_year.business.display_currency,
        "status_scope": status_scope,
        "generated_at": now_tehran(),
        "unofficial_banner": UNOFFICIAL_MANAGEMENT_BANNER if unofficial else "",
        "opening_not_posted": opening_missing,
        "opening_not_posted_message": (
            "سند افتتاحیه سال مالی گذشته (P-20) هنوز ثبت نشده است؛ مانده‌های انتقالی تا بستن سال قبل به‌صورت موقت محاسبه می‌شوند."
            if opening_missing
            else ""
        ),
    }


def _jalali_period_key_and_label(d: datetime.date, *, group_by: str) -> tuple[str, str]:
    jd = jdatetime.date.fromgregorian(date=d)
    if group_by == "day":
        return f"{jd.year:04d}-{jd.month:02d}-{jd.day:02d}", f"{jd.year:04d}/{jd.month:02d}/{jd.day:02d}"
    return f"{jd.year:04d}-{jd.month:02d}", f"{JALALI_MONTH_NAMES.get(jd.month, str(jd.month))} {jd.year}"


# ---------------------------------------------------------------------------
# 1. Party Reports
# ---------------------------------------------------------------------------


def _party_chronological_events(
    *,
    fiscal_year: FiscalYear,
    party: Party,
    up_to_date: datetime.date,
) -> list[dict[str, Any]]:
    """Build reproducible chronological events affecting AR (1104) & AP (2101) for a Party."""
    business = fiscal_year.business
    events: list[dict[str, Any]] = []

    opbs = OpeningPartyBalance.objects.filter(
        business=business,
        party=party,
        status=OpeningPartyBalance.STATUS_POSTED,
        effective_date__lte=up_to_date,
    ).order_by("effective_date", "id")
    for opb in opbs:
        ar_delta = 0
        ap_delta = 0
        if opb.account_code == OpeningPartyBalance.ACC_AR:
            ar_delta = opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_DEBIT else -opb.amount_rial
        else:
            ap_delta = opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_CREDIT else -opb.amount_rial
        events.append(
            {
                "effective_date": opb.effective_date,
                "sort_order": 1,
                "doc_id": opb.id,
                "doc_type": "opening_party_balance",
                "doc_label": "مانده افتتاحیه",
                "doc_number": f"OPB-{opb.id}",
                "description": f"افتتاحیه {opb.get_account_code_display()}",
                "ar_delta": ar_delta,
                "ap_delta": ap_delta,
                "debit": opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_DEBIT else 0,
                "credit": opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_CREDIT else 0,
            }
        )

    invoices = Invoice.objects.filter(
        business=business,
        party=party,
        status=Invoice.STATUS_POSTED,
        effective_date__lte=up_to_date,
    ).order_by("effective_date", "number", "id")
    for inv in invoices:
        ar_delta = 0
        ap_delta = 0
        debit = 0
        credit = 0
        if inv.invoice_type == Invoice.TYPE_SALES:
            ar_delta = inv.net_total_rial
            debit = inv.net_total_rial
        elif inv.invoice_type == Invoice.TYPE_SALES_RETURN:
            ar_delta = -inv.net_total_rial
            credit = inv.net_total_rial
        elif inv.invoice_type == Invoice.TYPE_PURCHASE:
            ap_delta = inv.net_total_rial
            credit = inv.net_total_rial
        elif inv.invoice_type == Invoice.TYPE_PURCHASE_RETURN:
            ap_delta = -inv.net_total_rial
            debit = inv.net_total_rial
        events.append(
            {
                "effective_date": inv.effective_date,
                "sort_order": 2,
                "doc_id": inv.id,
                "doc_type": "invoice",
                "doc_label": inv.get_invoice_type_display(),
                "doc_number": str(inv.number or inv.id),
                "description": inv.description or inv.get_invoice_type_display(),
                "ar_delta": ar_delta,
                "ap_delta": ap_delta,
                "debit": debit,
                "credit": credit,
            }
        )

    txs = CashTransaction.objects.filter(
        business=business,
        party=party,
        status=CashTransaction.STATUS_POSTED,
        effective_date__lte=up_to_date,
        tx_type__in=(
            CashTransaction.TX_RECEIPT,
            CashTransaction.TX_PAYMENT,
            CashTransaction.TX_CUSTOMER_REFUND,
            CashTransaction.TX_VENDOR_REFUND,
            CashTransaction.TX_EXPENSE_ACCRUED,
        ),
    ).order_by("effective_date", "number", "id")
    for tx in txs:
        ar_delta = 0
        ap_delta = 0
        debit = 0
        credit = 0
        if tx.tx_type == CashTransaction.TX_RECEIPT:
            ar_delta = -tx.amount_rial
            credit = tx.amount_rial
        elif tx.tx_type == CashTransaction.TX_CUSTOMER_REFUND:
            ar_delta = tx.amount_rial
            debit = tx.amount_rial
        elif tx.tx_type == CashTransaction.TX_PAYMENT:
            ap_delta = -tx.amount_rial
            debit = tx.amount_rial
        elif tx.tx_type == CashTransaction.TX_VENDOR_REFUND:
            ap_delta = tx.amount_rial
            credit = tx.amount_rial
        elif tx.tx_type == CashTransaction.TX_EXPENSE_ACCRUED:
            ap_delta = tx.amount_rial
            credit = tx.amount_rial
        events.append(
            {
                "effective_date": tx.effective_date,
                "sort_order": 3,
                "doc_id": tx.id,
                "doc_type": "cash_tx",
                "doc_label": tx.get_tx_type_display(),
                "doc_number": str(tx.number or tx.id),
                "description": tx.description or tx.get_tx_type_display(),
                "ar_delta": ar_delta,
                "ap_delta": ap_delta,
                "debit": debit,
                "credit": credit,
            }
        )

    for adj in PartyAdjustment.objects.filter(
        business=business,
        party=party,
        status=PartyAdjustment.STATUS_POSTED,
        effective_date__lte=up_to_date,
    ).order_by("effective_date", "number", "id"):
        delta = adj.amount_rial if adj.direction == PartyAdjustment.DIR_INCREASE else -adj.amount_rial
        ar_delta = delta if adj.account_code == PartyAdjustment.ACCOUNT_AR else 0
        ap_delta = delta if adj.account_code == PartyAdjustment.ACCOUNT_AP else 0
        is_debit = (
            (adj.account_code == PartyAdjustment.ACCOUNT_AR and adj.direction == PartyAdjustment.DIR_INCREASE)
            or (adj.account_code == PartyAdjustment.ACCOUNT_AP and adj.direction == PartyAdjustment.DIR_DECREASE)
        )
        events.append(
            {
                "effective_date": adj.effective_date,
                "sort_order": 4,
                "doc_id": adj.id,
                "doc_type": "party_adjustment",
                "doc_label": "سند تعدیل طرف‌حساب (P-25)",
                "doc_number": str(adj.number or adj.id),
                "description": adj.description or "سند تعدیل طرف‌حساب (P-25)",
                "ar_delta": ar_delta,
                "ap_delta": ap_delta,
                "debit": adj.amount_rial if is_debit else 0,
                "credit": adj.amount_rial if not is_debit else 0,
            }
        )

    events.sort(key=lambda e: (e["effective_date"], e["sort_order"], e["doc_id"]))
    return events


def party_statement_report(
    *,
    fiscal_year: FiscalYear,
    party: Party,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    """Reproducible chronological Party Statement across AR (1104) and AP (2101)."""
    if party.business_id != fiscal_year.business_id:
        raise ValidationError("طرف‌حساب متعلق به این کسب‌وکار نیست.")

    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    all_events = _party_chronological_events(
        fiscal_year=fiscal_year, party=party, up_to_date=end
    )

    opening_ar = 0
    opening_ap = 0
    rows: list[dict[str, Any]] = []
    running_ar = 0
    running_ap = 0

    for ev in all_events:
        if ev["effective_date"] < start:
            opening_ar += ev["ar_delta"]
            opening_ap += ev["ap_delta"]
            running_ar = opening_ar
            running_ap = opening_ap
        else:
            running_ar += ev["ar_delta"]
            running_ap += ev["ap_delta"]
            rows.append(
                {
                    **ev,
                    "running_ar": running_ar,
                    "running_ap": running_ap,
                    "running_net": running_ar - running_ap,
                }
            )

    meta = _report_meta(fiscal_year, date_from=start, date_to=end)
    return {
        **meta,
        "party": party,
        "opening_ar": opening_ar,
        "opening_ap": opening_ap,
        "opening_net": opening_ar - opening_ap,
        "ending_ar": running_ar,
        "ending_ap": running_ap,
        "ending_net": running_ar - running_ap,
        "rows": rows,
    }


def party_balances_report(
    *,
    fiscal_year: FiscalYear,
    as_of_date: datetime.date | None = None,
    include_zero: bool = False,
) -> dict[str, Any]:
    """AR (1104) & AP (2101) balances per Party within FiscalYear up to as_of_date."""
    business = fiscal_year.business
    _, end = _clamp_period_dates(fiscal_year, fiscal_year.start_date, as_of_date)

    ar_by_party: dict[int, int] = defaultdict(int)
    ap_by_party: dict[int, int] = defaultdict(int)

    for opb in OpeningPartyBalance.objects.filter(
        business=business,
        status=OpeningPartyBalance.STATUS_POSTED,
        effective_date__lte=end,
    ):
        if opb.account_code == OpeningPartyBalance.ACC_AR:
            delta = opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_DEBIT else -opb.amount_rial
            ar_by_party[opb.party_id] += delta
        else:
            delta = opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_CREDIT else -opb.amount_rial
            ap_by_party[opb.party_id] += delta

    for row in (
        Invoice.objects.filter(
            business=business,
            status=Invoice.STATUS_POSTED,
            effective_date__lte=end,
        )
        .values("party_id", "invoice_type")
        .annotate(total=Sum("net_total_rial"))
    ):
        pid = row["party_id"]
        amt = int(row["total"] or 0)
        t = row["invoice_type"]
        if t == Invoice.TYPE_SALES:
            ar_by_party[pid] += amt
        elif t == Invoice.TYPE_SALES_RETURN:
            ar_by_party[pid] -= amt
        elif t == Invoice.TYPE_PURCHASE:
            ap_by_party[pid] += amt
        elif t == Invoice.TYPE_PURCHASE_RETURN:
            ap_by_party[pid] -= amt

    for row in (
        CashTransaction.objects.filter(
            business=business,
            status=CashTransaction.STATUS_POSTED,
            party__isnull=False,
            effective_date__lte=end,
            tx_type__in=(
                CashTransaction.TX_RECEIPT,
                CashTransaction.TX_PAYMENT,
                CashTransaction.TX_CUSTOMER_REFUND,
                CashTransaction.TX_VENDOR_REFUND,
                CashTransaction.TX_EXPENSE_ACCRUED,
            ),
        )
        .values("party_id", "tx_type")
        .annotate(total=Sum("amount_rial"))
    ):
        pid = row["party_id"]
        amt = int(row["total"] or 0)
        t = row["tx_type"]
        if t == CashTransaction.TX_RECEIPT:
            ar_by_party[pid] -= amt
        elif t == CashTransaction.TX_CUSTOMER_REFUND:
            ar_by_party[pid] += amt
        elif t == CashTransaction.TX_PAYMENT:
            ap_by_party[pid] -= amt
        elif t in (CashTransaction.TX_VENDOR_REFUND, CashTransaction.TX_EXPENSE_ACCRUED):
            ap_by_party[pid] += amt

    parties = list(Party.objects.filter(business=business).order_by("-is_system", "name"))
    rows: list[dict[str, Any]] = []
    total_ar = 0
    total_ap = 0
    for p in parties:
        ar_val = ar_by_party.get(p.id, 0)
        ap_val = ap_by_party.get(p.id, 0)
        if not include_zero and ar_val == 0 and ap_val == 0:
            continue
        total_ar += ar_val
        total_ap += ap_val
        rows.append(
            {
                "party": p,
                "ar_balance": ar_val,
                "ap_balance": ap_val,
                "net_balance": ar_val - ap_val,
            }
        )

    meta = _report_meta(fiscal_year, date_from=fiscal_year.start_date, date_to=end)
    return {
        **meta,
        "rows": rows,
        "total_ar": total_ar,
        "total_ap": total_ap,
        "total_net": total_ar - total_ap,
    }


def open_invoices_report(
    *,
    fiscal_year: FiscalYear,
    party: Party | None = None,
    invoice_type: str | None = None,
) -> dict[str, Any]:
    """Open sales/purchase invoices and open AR/AP opening balances with remaining amounts."""
    business = fiscal_year.business
    qs = (
        Invoice.objects.filter(
            business=business,
            status=Invoice.STATUS_POSTED,
            invoice_type__in=(Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE),
            effective_date__lte=fiscal_year.end_date,
        )
        .select_related("party")
        .order_by("effective_date", "number", "id")
    )
    if party is not None:
        qs = qs.filter(party=party)
    if invoice_type in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE):
        qs = qs.filter(invoice_type=invoice_type)

    rows: list[dict[str, Any]] = []
    total_open_ar = 0
    total_open_ap = 0
    for inv in qs:
        bal_info = get_invoice_open_balance(inv)
        if bal_info["open_balance"] <= 0:
            continue
        if inv.invoice_type == Invoice.TYPE_SALES:
            total_open_ar += bal_info["open_balance"]
        else:
            total_open_ap += bal_info["open_balance"]
        rows.append(
            {
                "kind": "invoice",
                "invoice": inv,
                "party": inv.party,
                "doc_label": inv.get_invoice_type_display(),
                "doc_number": inv.number,
                "effective_date": inv.effective_date,
                "effective_net": bal_info["effective_net"],
                "allocated": bal_info["active_allocations"],
                "open_balance": bal_info["open_balance"],
                "settlement_status": bal_info["settlement_status"],
            }
        )

    opb_qs = (
        OpeningPartyBalance.objects.filter(
            business=business,
            status=OpeningPartyBalance.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
        )
        .select_related("party")
        .order_by("effective_date", "id")
    )
    if party is not None:
        opb_qs = opb_qs.filter(party=party)
    for opb in opb_qs:
        is_ar_open = opb.account_code == OpeningPartyBalance.ACC_AR and opb.direction == OpeningPartyBalance.DIR_DEBIT
        is_ap_open = opb.account_code == OpeningPartyBalance.ACC_AP and opb.direction == OpeningPartyBalance.DIR_CREDIT
        if not (is_ar_open or is_ap_open):
            continue
        if invoice_type == Invoice.TYPE_SALES and not is_ar_open:
            continue
        if invoice_type == Invoice.TYPE_PURCHASE and not is_ap_open:
            continue
        open_amt = get_opening_balance_open_amount(opb)
        if open_amt <= 0:
            continue
        if is_ar_open:
            total_open_ar += open_amt
        else:
            total_open_ap += open_amt
        rows.append(
            {
                "kind": "opening_balance",
                "opening_balance": opb,
                "party": opb.party,
                "doc_label": "مانده افتتاحیه",
                "doc_number": f"OPB-{opb.id}",
                "effective_date": opb.effective_date,
                "effective_net": opb.amount_rial,
                "allocated": opb.amount_rial - open_amt,
                "open_balance": open_amt,
                "settlement_status": "partially_paid" if open_amt < opb.amount_rial else "open",
            }
        )

    meta = _report_meta(
        fiscal_year, date_from=fiscal_year.start_date, date_to=fiscal_year.end_date
    )
    return {
        **meta,
        "rows": rows,
        "total_open_ar": total_open_ar,
        "total_open_ap": total_open_ap,
    }


def unallocated_advances_report(
    *,
    fiscal_year: FiscalYear,
    party: Party | None = None,
) -> dict[str, Any]:
    """Unallocated customer receipts (advances), vendor prepayments, and excess return credits."""
    business = fiscal_year.business
    rows: list[dict[str, Any]] = []
    total_customer_advance = 0
    total_vendor_advance = 0

    tx_qs = (
        CashTransaction.objects.filter(
            business=business,
            status=CashTransaction.STATUS_POSTED,
            party__isnull=False,
            effective_date__lte=fiscal_year.end_date,
            tx_type__in=(CashTransaction.TX_RECEIPT, CashTransaction.TX_PAYMENT),
        )
        .select_related("party")
        .order_by("effective_date", "number", "id")
    )
    if party is not None:
        tx_qs = tx_qs.filter(party=party)

    for tx in tx_qs:
        rem, tx_party, side = get_source_remaining_capacity(
            business=business, source_type="cash_tx", source_id=tx.id
        )
        if rem <= 0:
            continue
        if side == "customer":
            total_customer_advance += rem
        else:
            total_vendor_advance += rem
        rows.append(
            {
                "source_type": "cash_tx",
                "source_id": tx.id,
                "party": tx_party,
                "side": side,
                "side_label": "پیش‌دریافت / بستانکاری مشتری" if side == "customer" else "پیش‌پرداخت به فروشنده",
                "doc_label": tx.get_tx_type_display(),
                "doc_number": str(tx.number or tx.id),
                "effective_date": tx.effective_date,
                "total_amount": tx.amount_rial,
                "allocated_amount": tx.amount_rial - rem,
                "unallocated_amount": rem,
            }
        )

    ret_qs = (
        Invoice.objects.filter(
            business=business,
            status=Invoice.STATUS_POSTED,
            effective_date__lte=fiscal_year.end_date,
            invoice_type__in=(Invoice.TYPE_SALES_RETURN, Invoice.TYPE_PURCHASE_RETURN),
        )
        .select_related("party", "reference_invoice")
        .order_by("effective_date", "number", "id")
    )
    if party is not None:
        ret_qs = ret_qs.filter(party=party)

    for ret_inv in ret_qs:
        rem, ret_party, side = get_source_remaining_capacity(
            business=business, source_type="return_credit", source_id=ret_inv.id
        )
        if rem <= 0:
            continue
        if side == "customer":
            total_customer_advance += rem
        else:
            total_vendor_advance += rem
        rows.append(
            {
                "source_type": "return_credit",
                "source_id": ret_inv.id,
                "party": ret_party,
                "side": side,
                "side_label": "اعتبار مازاد برگشت از فروش" if side == "customer" else "اعتبار مازاد برگشت از خرید",
                "doc_label": ret_inv.get_invoice_type_display(),
                "doc_number": str(ret_inv.number or ret_inv.id),
                "effective_date": ret_inv.effective_date,
                "total_amount": ret_inv.net_total_rial,
                "allocated_amount": max(0, ret_inv.net_total_rial - rem),
                "unallocated_amount": rem,
            }
        )

    meta = _report_meta(
        fiscal_year, date_from=fiscal_year.start_date, date_to=fiscal_year.end_date
    )
    return {
        **meta,
        "rows": rows,
        "total_customer_advance": total_customer_advance,
        "total_vendor_advance": total_vendor_advance,
    }


def party_aging_report(
    *,
    fiscal_year: FiscalYear,
    as_of_date: datetime.date | None = None,
) -> dict[str, Any]:
    """AR and AP aging analysis across 0-30, 31-60, 61-90, and 90+ day buckets."""
    business = fiscal_year.business
    ref_date = as_of_date or min(today_tehran(), fiscal_year.end_date)
    if ref_date < fiscal_year.start_date:
        ref_date = fiscal_year.start_date
    if ref_date > fiscal_year.end_date:
        ref_date = fiscal_year.end_date

    def _bucket_key(doc_date: datetime.date) -> str:
        age = max(0, (ref_date - doc_date).days)
        if age <= 30:
            return "0_30"
        if age <= 60:
            return "31_60"
        if age <= 90:
            return "61_90"
        return "90_plus"

    ar_by_party: dict[int, dict[str, Any]] = {}
    ap_by_party: dict[int, dict[str, Any]] = {}

    def _ensure_bucket(store: dict[int, dict[str, Any]], p: Party) -> dict[str, Any]:
        if p.id not in store:
            store[p.id] = {
                "party": p,
                "b_0_30": 0,
                "b_31_60": 0,
                "b_61_90": 0,
                "b_90_plus": 0,
                "total": 0,
            }
        return store[p.id]

    for inv in (
        Invoice.objects.filter(
            business=business,
            status=Invoice.STATUS_POSTED,
            invoice_type__in=(Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE),
            effective_date__lte=ref_date,
        )
        .select_related("party")
        .order_by("effective_date", "id")
    ):
        bal_info = get_invoice_open_balance(inv)
        amt = bal_info["open_balance"]
        if amt <= 0:
            continue
        target_store = ar_by_party if inv.invoice_type == Invoice.TYPE_SALES else ap_by_party
        row = _ensure_bucket(target_store, inv.party)
        bk = _bucket_key(inv.effective_date)
        row[f"b_{bk}"] += amt
        row["total"] += amt

    for opb in (
        OpeningPartyBalance.objects.filter(
            business=business,
            status=OpeningPartyBalance.STATUS_POSTED,
            effective_date__lte=ref_date,
        )
        .select_related("party")
        .order_by("effective_date", "id")
    ):
        is_ar = opb.account_code == OpeningPartyBalance.ACC_AR and opb.direction == OpeningPartyBalance.DIR_DEBIT
        is_ap = opb.account_code == OpeningPartyBalance.ACC_AP and opb.direction == OpeningPartyBalance.DIR_CREDIT
        if not (is_ar or is_ap):
            continue
        amt = get_opening_balance_open_amount(opb)
        if amt <= 0:
            continue
        target_store = ar_by_party if is_ar else ap_by_party
        row = _ensure_bucket(target_store, opb.party)
        bk = _bucket_key(opb.effective_date)
        row[f"b_{bk}"] += amt
        row["total"] += amt

    def _summarize(store: dict[int, dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
        rows = sorted(store.values(), key=lambda r: (-r["total"], r["party"].name))
        totals = {
            "b_0_30": sum(r["b_0_30"] for r in rows),
            "b_31_60": sum(r["b_31_60"] for r in rows),
            "b_61_90": sum(r["b_61_90"] for r in rows),
            "b_90_plus": sum(r["b_90_plus"] for r in rows),
            "total": sum(r["total"] for r in rows),
        }
        return rows, totals

    ar_rows, ar_totals = _summarize(ar_by_party)
    ap_rows, ap_totals = _summarize(ap_by_party)

    meta = _report_meta(fiscal_year, date_from=fiscal_year.start_date, date_to=ref_date)
    return {
        **meta,
        "as_of_date": ref_date,
        "ar_rows": ar_rows,
        "ar_totals": ar_totals,
        "ap_rows": ap_rows,
        "ap_totals": ap_totals,
    }


# ---------------------------------------------------------------------------
# 2. Sales & Purchase Reports
# ---------------------------------------------------------------------------


def sales_purchase_report(
    *,
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    """Posted invoice list, item & party breakdown, returns, and discounts."""
    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business

    invoices = list(
        Invoice.objects.filter(
            business=business,
            fiscal_year=fiscal_year,
            status=Invoice.STATUS_POSTED,
            effective_date__gte=start,
            effective_date__lte=end,
        )
        .select_related("party")
        .prefetch_related("lines__item", "lines__expense_account")
        .order_by("effective_date", "number", "id")
    )

    by_item: dict[str, dict[str, Any]] = {}
    by_party: dict[int, dict[str, Any]] = {}
    invoice_rows: list[dict[str, Any]] = []
    return_rows: list[dict[str, Any]] = []
    discount_rows: list[dict[str, Any]] = []

    summary = {
        "gross_sales": 0,
        "sales_returns": 0,
        "sales_line_discount": 0,
        "sales_invoice_discount": 0,
        "net_sales": 0,
        "gross_purchases": 0,
        "purchase_returns": 0,
        "purchase_line_discount": 0,
        "purchase_invoice_discount": 0,
        "purchase_direct_cost": 0,
        "net_purchases": 0,
    }

    for inv in invoices:
        lines = list(inv.lines.all())
        line_disc_sum = sum(ln.line_discount_rial for ln in lines)
        total_disc = line_disc_sum + inv.invoice_discount_rial

        row_info = {
            "invoice": inv,
            "line_discount_rial": line_disc_sum,
            "total_discount_rial": total_disc,
        }
        invoice_rows.append(row_info)

        if inv.invoice_type in (Invoice.TYPE_SALES_RETURN, Invoice.TYPE_PURCHASE_RETURN):
            return_rows.append(inv)
        if total_disc > 0:
            discount_rows.append(row_info)

        # Party aggregation
        if inv.party_id not in by_party:
            by_party[inv.party_id] = {
                "party": inv.party,
                "sales_net": 0,
                "sales_return_net": 0,
                "sales_discount": 0,
                "purchase_net": 0,
                "purchase_return_net": 0,
                "purchase_discount": 0,
                "invoice_count": 0,
            }
        p_entry = by_party[inv.party_id]
        p_entry["invoice_count"] += 1

        if inv.invoice_type == Invoice.TYPE_SALES:
            summary["gross_sales"] += inv.gross_total_rial
            summary["sales_line_discount"] += line_disc_sum
            summary["sales_invoice_discount"] += inv.invoice_discount_rial
            summary["net_sales"] += inv.net_total_rial
            p_entry["sales_net"] += inv.net_total_rial
            p_entry["sales_discount"] += total_disc
        elif inv.invoice_type == Invoice.TYPE_SALES_RETURN:
            summary["sales_returns"] += inv.net_total_rial
            summary["net_sales"] -= inv.net_total_rial
            p_entry["sales_return_net"] += inv.net_total_rial
        elif inv.invoice_type == Invoice.TYPE_PURCHASE:
            summary["gross_purchases"] += inv.gross_total_rial
            summary["purchase_line_discount"] += line_disc_sum
            summary["purchase_invoice_discount"] += inv.invoice_discount_rial
            summary["purchase_direct_cost"] += inv.direct_cost_rial
            summary["net_purchases"] += inv.net_total_rial
            p_entry["purchase_net"] += inv.net_total_rial
            p_entry["purchase_discount"] += total_disc
        elif inv.invoice_type == Invoice.TYPE_PURCHASE_RETURN:
            summary["purchase_returns"] += inv.net_total_rial
            summary["net_purchases"] -= inv.net_total_rial
            p_entry["purchase_return_net"] += inv.net_total_rial

        # Item / Expense aggregation
        for ln in lines:
            if ln.item_id:
                key = f"item:{ln.item_id}"
                label = ln.item.name
                code = ln.item.code
                unit = ln.item.base_unit
            elif ln.expense_account_id:
                key = f"exp:{ln.expense_account_id}"
                label = f"{ln.expense_account.name} (هزینه)"
                code = ln.expense_account.code
                unit = "— "
            else:
                key = f"misc:{ln.id}"
                label = ln.description or "سایر"
                code = "—"
                unit = "—"

            if key not in by_item:
                by_item[key] = {
                    "code": code,
                    "name": label,
                    "base_unit": unit,
                    "sales_qty_milli": 0,
                    "sales_net": 0,
                    "sales_return_qty_milli": 0,
                    "sales_return_net": 0,
                    "purchase_qty_milli": 0,
                    "purchase_net": 0,
                    "purchase_return_qty_milli": 0,
                    "purchase_return_net": 0,
                }
            it_entry = by_item[key]
            if inv.invoice_type == Invoice.TYPE_SALES:
                it_entry["sales_qty_milli"] += ln.qty_milli
                it_entry["sales_net"] += ln.net_amount_rial
            elif inv.invoice_type == Invoice.TYPE_SALES_RETURN:
                it_entry["sales_return_qty_milli"] += ln.qty_milli
                it_entry["sales_return_net"] += ln.net_amount_rial
            elif inv.invoice_type == Invoice.TYPE_PURCHASE:
                it_entry["purchase_qty_milli"] += ln.qty_milli
                it_entry["purchase_net"] += ln.net_amount_rial
            elif inv.invoice_type == Invoice.TYPE_PURCHASE_RETURN:
                it_entry["purchase_return_qty_milli"] += ln.qty_milli
                it_entry["purchase_return_net"] += ln.net_amount_rial

    summary["total_sales_discount"] = summary["sales_line_discount"] + summary["sales_invoice_discount"]
    summary["total_purchase_discount"] = summary["purchase_line_discount"] + summary["purchase_invoice_discount"]

    item_rows = sorted(by_item.values(), key=lambda r: r["code"])
    party_rows = sorted(by_party.values(), key=lambda r: -(r["sales_net"] + r["purchase_net"]))

    meta = _report_meta(fiscal_year, date_from=start, date_to=end)
    return {
        **meta,
        "summary": summary,
        "invoices": invoice_rows,
        "by_item": item_rows,
        "by_party": party_rows,
        "returns": return_rows,
        "discounts": discount_rows,
    }


# ---------------------------------------------------------------------------
# 3. Inventory Reports
# ---------------------------------------------------------------------------


def inventory_status_report(*, fiscal_year: FiscalYear) -> dict[str, Any]:
    """Current stock quantities, exact weighted averages, and values across warehouses."""
    business = fiscal_year.business
    balances = list(
        StockBalance.objects.filter(business=business, item__item_type=Item.TYPE_GOODS)
        .select_related("item", "warehouse")
        .order_by("item__code", "warehouse__name")
    )

    rows: list[dict[str, Any]] = []
    total_value_rial = 0
    total_uncovered_value_rial = 0
    for bal in balances:
        avg_per_milli = compute_current_moving_avg_per_milli(bal)
        avg_per_base_unit = round_half_up_abs(avg_per_milli * 1000) if bal.qty_milli > 0 else 0
        total_value_rial += bal.value_rial
        total_uncovered_value_rial += bal.uncovered_negative_value_rial
        rows.append(
            {
                "item": bal.item,
                "warehouse": bal.warehouse,
                "qty_milli": bal.qty_milli,
                "value_rial": bal.value_rial,
                "avg_unit_cost_rial": avg_per_base_unit,
                "avg_exact_fraction": f"{avg_per_milli.numerator}/{avg_per_milli.denominator}",
                "last_purchase_unit_cost": bal.last_purchase_unit_cost,
                "uncovered_negative_qty_milli": bal.uncovered_negative_qty_milli,
                "uncovered_negative_value_rial": bal.uncovered_negative_value_rial,
                "is_negative": bal.qty_milli < 0,
            }
        )

    meta = _report_meta(
        fiscal_year, date_from=fiscal_year.start_date, date_to=fiscal_year.end_date
    )
    return {
        **meta,
        "rows": rows,
        "total_value_rial": total_value_rial,
        "total_uncovered_value_rial": total_uncovered_value_rial,
    }


def negative_provisional_stock_report(*, fiscal_year: FiscalYear) -> dict[str, Any]:
    """Uncovered negative balances and provisional sales lines needing P-17 coverage."""
    business = fiscal_year.business
    negative_balances = list(
        StockBalance.objects.filter(business=business, uncovered_negative_qty_milli__gt=0)
        .select_related("item", "warehouse")
        .order_by("item__code")
    )
    provisional_lines = list(
        InvoiceLine.objects.filter(
            invoice__business=business,
            invoice__fiscal_year=fiscal_year,
            invoice__status=Invoice.STATUS_POSTED,
            is_provisional_cost=True,
        )
        .select_related("invoice", "invoice__party", "item")
        .order_by("invoice__effective_date", "invoice__number", "id")
    )

    meta = _report_meta(
        fiscal_year, date_from=fiscal_year.start_date, date_to=fiscal_year.end_date
    )
    return {
        **meta,
        "negative_balances": negative_balances,
        "provisional_lines": provisional_lines,
        "has_negative_or_provisional": bool(negative_balances),
    }


def inventory_rebuild_report(*, fiscal_year: FiscalYear) -> dict[str, Any]:
    """Run read-only rebuild_stock_balance verification across every goods Item/Warehouse pair."""
    business = fiscal_year.business
    warehouses = list(Warehouse.objects.filter(business=business).order_by("-is_default", "id"))
    goods_items = list(Item.objects.filter(business=business, item_type=Item.TYPE_GOODS).order_by("code"))

    # Pair all existing StockBalances + StockMovements
    pairs: set[tuple[int, int]] = set(
        StockBalance.objects.filter(business=business).values_list("item_id", "warehouse_id")
    )
    pairs.update(
        StockMovement.objects.filter(business=business).values_list("item_id", "warehouse_id")
    )
    item_map = {it.id: it for it in goods_items}
    wh_map = {wh.id: wh for wh in warehouses}

    rows: list[dict[str, Any]] = []
    any_discrepancy = False
    for item_id, wh_id in sorted(pairs):
        item = item_map.get(item_id)
        wh = wh_map.get(wh_id)
        if item is None or wh is None:
            continue
        res = rebuild_stock_balance(business=business, item=item, warehouse=wh)
        has_diff = res["qty_diff"] != 0 or res["value_diff"] != 0
        if has_diff:
            any_discrepancy = True
        rows.append(
            {
                "item": item,
                "warehouse": wh,
                **res,
                "has_discrepancy": has_diff,
            }
        )

    meta = _report_meta(
        fiscal_year, date_from=fiscal_year.start_date, date_to=fiscal_year.end_date
    )
    return {
        **meta,
        "rows": rows,
        "all_matched": not any_discrepancy,
    }


# ---------------------------------------------------------------------------
# 4. Cash & Bank Summary Report
# ---------------------------------------------------------------------------


def cash_bank_summary_report(
    *,
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    """Cash/bank balances, period inflows/outflows, negative highlights, and P-12 transfers."""
    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business

    accounts = list(
        FinancialAccount.objects.filter(business=business).order_by("account_type", "name")
    )
    rows: list[dict[str, Any]] = []
    total_settled_cash = 0
    total_settled_bank = 0
    total_in_transit = 0
    any_negative = False

    for fa in accounts:
        settled = get_financial_account_balance(fa, bucket=CashMovement.BUCKET_SETTLED)
        in_transit = get_financial_account_balance(fa, bucket=CashMovement.BUCKET_IN_TRANSIT)
        mv_qs = CashMovement.objects.filter(
            business=business,
            financial_account=fa,
            effective_date__gte=start,
            effective_date__lte=end,
        )
        inflow = int(
            mv_qs.filter(direction=CashMovement.DIR_IN).aggregate(s=Sum("amount_rial"))["s"] or 0
        )
        outflow = int(
            mv_qs.filter(direction=CashMovement.DIR_OUT).aggregate(s=Sum("amount_rial"))["s"] or 0
        )
        is_neg = settled < 0 or in_transit < 0
        if is_neg:
            any_negative = True
        if fa.account_type == FinancialAccount.TYPE_CASH:
            total_settled_cash += settled
        else:
            total_settled_bank += settled
        total_in_transit += in_transit

        rows.append(
            {
                "account": fa,
                "settled_balance": settled,
                "in_transit_balance": in_transit,
                "period_inflow": inflow,
                "period_outflow": outflow,
                "is_negative": is_neg,
            }
        )

    transfers = list(
        CashTransaction.objects.filter(
            business=business,
            fiscal_year=fiscal_year,
            status=CashTransaction.STATUS_POSTED,
            tx_type=CashTransaction.TX_TRANSFER,
            effective_date__gte=start,
            effective_date__lte=end,
        )
        .select_related("financial_account", "destination_financial_account")
        .order_by("effective_date", "number", "id")
    )

    meta = _report_meta(fiscal_year, date_from=start, date_to=end)
    return {
        **meta,
        "rows": rows,
        "transfers": transfers,
        "total_settled_cash": total_settled_cash,
        "total_settled_bank": total_settled_bank,
        "total_in_transit": total_in_transit,
        "any_negative": any_negative,
    }


# ---------------------------------------------------------------------------
# 5. Management Reports (Section 14.2 - PERM_VIEW_PROFIT_COST required in UI)
# ---------------------------------------------------------------------------


def _provisional_profit_state(business: Business) -> tuple[bool, list[StockBalance]]:
    uncovered = list(
        StockBalance.objects.filter(business=business, uncovered_negative_qty_milli__gt=0)
        .select_related("item", "warehouse")
        .order_by("item__code")
    )
    return bool(uncovered), uncovered


def gross_profit_report(
    *,
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    group_by: str = "month",
) -> dict[str, Any]:
    """Management Gross Profit report by period and item (attaches provisional warning if uncovered negative stock)."""
    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business

    sales_lines = list(
        InvoiceLine.objects.filter(
            invoice__business=business,
            invoice__fiscal_year=fiscal_year,
            invoice__status=Invoice.STATUS_POSTED,
            invoice__invoice_type__in=(Invoice.TYPE_SALES, Invoice.TYPE_SALES_RETURN),
            invoice__effective_date__gte=start,
            invoice__effective_date__lte=end,
        )
        .select_related("invoice", "item")
        .order_by("invoice__effective_date", "invoice_id", "line_no")
    )

    by_period: dict[str, dict[str, Any]] = {}
    by_item: dict[str, dict[str, Any]] = {}
    total_net_sales = 0
    total_cogs = 0

    for ln in sales_lines:
        sign = 1 if ln.invoice.invoice_type == Invoice.TYPE_SALES else -1
        net_rev = sign * ln.net_amount_rial
        cost_val = sign * ln.final_total_cost_rial
        total_net_sales += net_rev
        total_cogs += cost_val

        pkey, plabel = _jalali_period_key_and_label(
            ln.invoice.effective_date, group_by=group_by
        )
        if pkey not in by_period:
            by_period[pkey] = {
                "period_key": pkey,
                "period_label": plabel,
                "net_sales": 0,
                "cogs": 0,
                "gross_profit": 0,
            }
        by_period[pkey]["net_sales"] += net_rev
        by_period[pkey]["cogs"] += cost_val
        by_period[pkey]["gross_profit"] = (
            by_period[pkey]["net_sales"] - by_period[pkey]["cogs"]
        )

        if ln.item_id:
            ikey = str(ln.item_id)
            code = ln.item.code
            name = ln.item.name
            item_type = ln.item.get_item_type_display()
        else:
            ikey = f"line:{ln.id}"
            code = "—"
            name = ln.description or "سایر"
            item_type = "—"

        if ikey not in by_item:
            by_item[ikey] = {
                "code": code,
                "name": name,
                "item_type": item_type,
                "net_qty_milli": 0,
                "net_sales": 0,
                "cogs": 0,
                "gross_profit": 0,
            }
        by_item[ikey]["net_qty_milli"] += sign * ln.qty_milli
        by_item[ikey]["net_sales"] += net_rev
        by_item[ikey]["cogs"] += cost_val
        by_item[ikey]["gross_profit"] = (
            by_item[ikey]["net_sales"] - by_item[ikey]["cogs"]
        )

    period_rows = [by_period[k] for k in sorted(by_period.keys())]
    item_rows = sorted(by_item.values(), key=lambda r: (-r["gross_profit"], r["code"]))

    has_provisional_warning, uncovered_balances = _provisional_profit_state(business)
    warning_msg = (
        "هشدار: به دلیل وجود موجودی منفی پوشش‌نیافته، بهای تمام‌شده و سود ناخالص فعلی موقت (Provisional) است و پس از ثبت خرید/تعدیل P-17 اصلاح خواهد شد."
        if has_provisional_warning
        else ""
    )

    meta = _report_meta(
        fiscal_year,
        date_from=start,
        date_to=end,
        status_scope=STATUS_SCOPE_POSTED,
        unofficial=True,
    )
    return {
        **meta,
        "group_by": group_by,
        "total_net_sales": total_net_sales,
        "total_cogs": total_cogs,
        "total_gross_profit": total_net_sales - total_cogs,
        "period_rows": period_rows,
        "item_rows": item_rows,
        "has_provisional_profit_warning": has_provisional_warning,
        "provisional_warning_message": warning_msg,
        "uncovered_balances": uncovered_balances,
    }


def simple_income_statement_report(
    *,
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    """Simple Income Statement (Section 14.2) strictly excluding closing entries (P-19)."""
    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business

    lines_agg = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
            journal_entry__effective_date__gte=start,
            journal_entry__effective_date__lte=end,
            account__code__regex=r"^[456]",
        )
        .exclude(
            Q(journal_entry__entry_role=JournalEntry.ROLE_CLOSING)
            | Q(journal_entry__reversed_entry__entry_role=JournalEntry.ROLE_CLOSING)
        )
        .values("account__code", "account__name")
        .annotate(d=Sum("debit"), c=Sum("credit"))
        .order_by("account__code")
    )

    revenue_rows: list[dict[str, Any]] = []
    cogs_rows: list[dict[str, Any]] = []
    expense_rows: list[dict[str, Any]] = []

    total_revenue = 0
    total_cogs = 0
    total_operating_expenses = 0

    for row in lines_agg:
        code = row["account__code"]
        name = row["account__name"]
        d = int(row["d"] or 0)
        c = int(row["c"] or 0)
        if code.startswith("4"):
            net = c - d
            if net != 0:
                revenue_rows.append({"code": code, "name": name, "amount": net})
                total_revenue += net
        elif code.startswith("5"):
            net = d - c
            if net != 0:
                cogs_rows.append({"code": code, "name": name, "amount": net})
                total_cogs += net
        elif code.startswith("6"):
            net = d - c
            if net != 0:
                expense_rows.append({"code": code, "name": name, "amount": net})
                total_operating_expenses += net

    gross_profit = total_revenue - total_cogs
    net_profit = gross_profit - total_operating_expenses

    has_provisional_warning, uncovered_balances = _provisional_profit_state(business)
    warning_msg = (
        "هشدار: وجود موجودی منفی پوشش‌نیافته باعث موقتی بودن بهای تمام‌شده و سود دوره است."
        if has_provisional_warning
        else ""
    )

    meta = _report_meta(
        fiscal_year,
        date_from=start,
        date_to=end,
        status_scope=f"{STATUS_SCOPE_GL} — بدون سند بستن حساب‌ها",
        unofficial=True,
    )
    return {
        **meta,
        "revenue_rows": revenue_rows,
        "cogs_rows": cogs_rows,
        "expense_rows": expense_rows,
        "total_revenue": total_revenue,
        "total_cogs": total_cogs,
        "gross_profit": gross_profit,
        "total_operating_expenses": total_operating_expenses,
        "net_profit": net_profit,
        "has_provisional_profit_warning": has_provisional_warning,
        "provisional_warning_message": warning_msg,
        "uncovered_balances": uncovered_balances,
    }


def simple_balance_sheet_report(
    *,
    fiscal_year: FiscalYear,
    as_of_date: datetime.date | None = None,
) -> dict[str, Any]:
    """Simple Balance Sheet from COA groups 1, 2, 3 plus unclosed current-year net profit."""
    business = fiscal_year.business
    _, end = _clamp_period_dates(fiscal_year, fiscal_year.start_date, as_of_date)

    # Collect FY chain while P-20 opening carry-forward is not yet posted (multi-year continuity)
    curr_fy = FiscalYear.objects.get(pk=fiscal_year.pk)
    fy_ids = [curr_fy.id]
    while curr_fy.opening_entry_id is None:
        prev_fy = (
            FiscalYear.objects.filter(business=business, end_date__lt=curr_fy.start_date)
            .order_by("-end_date")
            .first()
        )
        if prev_fy is None:
            break
        fy_ids.append(prev_fy.id)
        curr_fy = prev_fy

    lines_agg = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__fiscal_year_id__in=fy_ids,
            journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
            journal_entry__effective_date__lte=end,
        )
        .values("account__code", "account__name")
        .annotate(d=Sum("debit"), c=Sum("credit"))
        .order_by("account__code")
    )

    asset_rows: list[dict[str, Any]] = []
    liability_rows: list[dict[str, Any]] = []
    equity_rows: list[dict[str, Any]] = []

    total_assets = 0
    total_liabilities = 0
    total_equity_accounts = 0
    unclosed_pnl = 0  # (4xxx net credit) - (5xxx + 6xxx net debit)

    for row in lines_agg:
        code = row["account__code"]
        name = row["account__name"]
        d = int(row["d"] or 0)
        c = int(row["c"] or 0)
        if code.startswith("1"):
            bal = d - c
            if bal != 0:
                asset_rows.append({"code": code, "name": name, "amount": bal})
                total_assets += bal
        elif code.startswith("2"):
            bal = c - d
            if bal != 0:
                liability_rows.append({"code": code, "name": name, "amount": bal})
                total_liabilities += bal
        elif code.startswith("3"):
            bal = c - d
            if bal != 0:
                equity_rows.append({"code": code, "name": name, "amount": bal})
                total_equity_accounts += bal
        elif code.startswith("4"):
            unclosed_pnl += c - d
        elif code.startswith("5") or code.startswith("6"):
            unclosed_pnl -= d - c

    total_equity = total_equity_accounts + unclosed_pnl
    total_liabilities_and_equity = total_liabilities + total_equity

    meta = _report_meta(
        fiscal_year,
        date_from=fiscal_year.start_date,
        date_to=end,
        status_scope=STATUS_SCOPE_GL,
        unofficial=True,
    )
    return {
        **meta,
        "as_of_date": end,
        "asset_rows": asset_rows,
        "liability_rows": liability_rows,
        "equity_rows": equity_rows,
        "unclosed_net_profit": unclosed_pnl,
        "total_assets": total_assets,
        "total_liabilities": total_liabilities,
        "total_equity_accounts": total_equity_accounts,
        "total_equity": total_equity,
        "total_liabilities_and_equity": total_liabilities_and_equity,
        "is_balanced": total_assets == total_liabilities_and_equity,
    }


# ---------------------------------------------------------------------------
# 6. Dashboard KPI Summary (Section 19)
# ---------------------------------------------------------------------------


def dashboard_kpis(*, fiscal_year: FiscalYear, include_profit: bool = True) -> dict[str, Any]:
    """Mobile-friendly KPI metrics for the main Reporting Dashboard."""
    business = fiscal_year.business
    today = today_tehran()
    as_of = min(today, fiscal_year.end_date)
    if as_of < fiscal_year.start_date:
        as_of = fiscal_year.end_date

    # Sales this period
    sales_total = int(
        Invoice.objects.filter(
            business=business,
            fiscal_year=fiscal_year,
            status=Invoice.STATUS_POSTED,
            invoice_type=Invoice.TYPE_SALES,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    sales_returns_total = int(
        Invoice.objects.filter(
            business=business,
            fiscal_year=fiscal_year,
            status=Invoice.STATUS_POSTED,
            invoice_type=Invoice.TYPE_SALES_RETURN,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    net_sales = sales_total - sales_returns_total

    # Today's sales (if within fiscal year)
    today_sales = int(
        Invoice.objects.filter(
            business=business,
            fiscal_year=fiscal_year,
            status=Invoice.STATUS_POSTED,
            invoice_type=Invoice.TYPE_SALES,
            effective_date=today,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )

    cash_bank = cash_bank_summary_report(fiscal_year=fiscal_year)
    parties_bal = party_balances_report(fiscal_year=fiscal_year)
    inv_status = inventory_status_report(fiscal_year=fiscal_year)
    neg_prov = negative_provisional_stock_report(fiscal_year=fiscal_year)

    gross_profit_val = None
    has_prov_warning = neg_prov["has_negative_or_provisional"]
    if include_profit:
        gp = gross_profit_report(fiscal_year=fiscal_year)
        gross_profit_val = gp["total_gross_profit"]

    opening_missing = is_opening_not_posted(fiscal_year)
    return {
        "fiscal_year": fiscal_year,
        "display_currency": business.display_currency,
        "generated_at": now_tehran(),
        "opening_not_posted": opening_missing,
        "opening_not_posted_message": (
            "سند افتتاحیه سال مالی گذشته (P-20) هنوز ثبت نشده است؛ مانده‌ها تا بستن سال قبل به‌صورت موقت محاسبه می‌شوند."
            if opening_missing
            else ""
        ),
        "net_sales": net_sales,
        "today_sales": today_sales,
        "cash_balance": cash_bank["total_settled_cash"],
        "bank_balance": cash_bank["total_settled_bank"],
        "in_transit_balance": cash_bank["total_in_transit"],
        "any_negative_cash": cash_bank["any_negative"],
        "total_receivables": parties_bal["total_ar"],
        "total_payables": parties_bal["total_ap"],
        "inventory_value": inv_status["total_value_rial"],
        "negative_stock_count": len(neg_prov["negative_balances"]),
        "provisional_lines_count": len(neg_prov["provisional_lines"]),
        "has_provisional_warning": has_prov_warning,
        "gross_profit": gross_profit_val,
    }

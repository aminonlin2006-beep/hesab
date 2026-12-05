"""Section 14.3 control-account reconciliation helper with Stage 7 multi-year continuity."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from django.db.models import Q, Sum

from apps.commerce.models import Invoice, OpeningPartyBalance
from apps.core.types import now_tehran
from apps.inventory.models import StockMovement
from apps.ledger.models import FiscalYear, JournalEntry, JournalLine
from apps.treasury.models import (
    CashMovement,
    CashTransaction,
    FinancialAccount,
    OpeningBatch,
    PartyAdjustment,
)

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


def _ledger_dim_net_debit(fiscal_year: FiscalYear, code: str) -> dict[int, int]:
    """Per-dimension_id GL net debit within fiscal_year, chaining prior years while P-20 is unposted."""
    res: dict[int, int] = defaultdict(int)
    for row in (
        JournalLine.objects.filter(
            journal_entry__business=fiscal_year.business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=FINALIZED_STATUSES,
            account__code=code,
            dimension_id__isnull=False,
        )
        .values("dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    ):
        res[row["dimension_id"]] += int(row["d"] or 0) - int(row["c"] or 0)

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
            for dim_id, val in _ledger_dim_net_debit(prev_fy, code).items():
                res[dim_id] += val
    return res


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

    # 1104 & 2101: Continuous Commercial AR/AP up to fiscal_year.end_date (Fix-16 as-of-date aware)
    end_dt = fiscal_year.end_date
    rev_after_batch_ids = set(
        OpeningBatch.objects.filter(
            business=business,
            status=OpeningBatch.STATUS_REVERSED,
            reversal_date__gt=end_dt,
        ).values_list("id", flat=True)
    )
    active_opb_q = Q(status=OpeningPartyBalance.STATUS_POSTED, effective_date__lte=end_dt) | Q(
        status=OpeningPartyBalance.STATUS_REVERSED,
        effective_date__lte=end_dt,
        opening_batch_id__in=rev_after_batch_ids,
    )
    active_inv_q = Q(status=Invoice.STATUS_POSTED, effective_date__lte=end_dt) | Q(
        status=Invoice.STATUS_REVERSED,
        effective_date__lte=end_dt,
        reversal_date__gt=end_dt,
    )
    active_tx_q = Q(status=CashTransaction.STATUS_POSTED, effective_date__lte=end_dt) | Q(
        status=CashTransaction.STATUS_REVERSED,
        effective_date__lte=end_dt,
        reversal_date__gt=end_dt,
    )
    active_adj_q = Q(status=PartyAdjustment.STATUS_POSTED, effective_date__lte=end_dt) | Q(
        status=PartyAdjustment.STATUS_REVERSED,
        effective_date__lte=end_dt,
        reversal_date__gt=end_dt,
    )

    gl_1104 = _ledger_account_net_debit(fiscal_year, "1104")
    gl_2101 = -_ledger_account_net_debit(fiscal_year, "2101")

    sub_ar_by_party: dict[int, int] = defaultdict(int)
    sub_ap_by_party: dict[int, int] = defaultdict(int)

    for opb in OpeningPartyBalance.objects.filter(active_opb_q, business=business):
        if opb.account_code == OpeningPartyBalance.ACC_AR:
            sub_ar_by_party[opb.party_id] += (
                opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_DEBIT else -opb.amount_rial
            )
        else:
            sub_ap_by_party[opb.party_id] += (
                opb.amount_rial if opb.direction == OpeningPartyBalance.DIR_CREDIT else -opb.amount_rial
            )

    for row in (
        Invoice.objects.filter(active_inv_q, business=business)
        .values("party_id", "invoice_type")
        .annotate(total=Sum("net_total_rial"))
    ):
        amt = int(row["total"] or 0)
        t = row["invoice_type"]
        if t == Invoice.TYPE_SALES:
            sub_ar_by_party[row["party_id"]] += amt
        elif t == Invoice.TYPE_SALES_RETURN:
            sub_ar_by_party[row["party_id"]] -= amt
        elif t == Invoice.TYPE_PURCHASE:
            sub_ap_by_party[row["party_id"]] += amt
        elif t == Invoice.TYPE_PURCHASE_RETURN:
            sub_ap_by_party[row["party_id"]] -= amt

    for row in (
        CashTransaction.objects.filter(active_tx_q, business=business, party__isnull=False)
        .values("party_id", "tx_type")
        .annotate(total=Sum("amount_rial"))
    ):
        amt = int(row["total"] or 0)
        t = row["tx_type"]
        if t == CashTransaction.TX_RECEIPT:
            sub_ar_by_party[row["party_id"]] -= amt
        elif t == CashTransaction.TX_CUSTOMER_REFUND:
            sub_ar_by_party[row["party_id"]] += amt
        elif t == CashTransaction.TX_PAYMENT:
            sub_ap_by_party[row["party_id"]] -= amt
        elif t in (CashTransaction.TX_VENDOR_REFUND, CashTransaction.TX_EXPENSE_ACCRUED):
            sub_ap_by_party[row["party_id"]] += amt

    for adj in PartyAdjustment.objects.filter(active_adj_q, business=business):
        delta = adj.amount_rial if adj.direction == PartyAdjustment.DIR_INCREASE else -adj.amount_rial
        if adj.account_code == PartyAdjustment.ACCOUNT_AR:
            sub_ar_by_party[adj.party_id] += delta
        else:
            sub_ap_by_party[adj.party_id] += delta

    from apps.treasury.cheques import cheque_party_totals

    chq_ar, chq_ap = cheque_party_totals(business, end_dt)
    for pid, delta in chq_ar.items():
        sub_ar_by_party[pid] += delta
    for pid, delta in chq_ap.items():
        sub_ap_by_party[pid] += delta

    sub_1104 = sum(sub_ar_by_party.values())
    sub_2101 = sum(sub_ap_by_party.values())

    # 1106: Inventory subledger value up to fiscal_year.end_date from immutable StockMovement
    gl_1106 = _ledger_account_net_debit(fiscal_year, "1106")
    mv_qs = StockMovement.objects.filter(business=business, effective_date__lte=end_dt)
    sub_1106_by_item: dict[int, int] = defaultdict(int)
    for row in mv_qs.values("item_id", "direction").annotate(v=Sum("value_rial")):
        val = int(row["v"] or 0)
        sub_1106_by_item[row["item_id"]] += val if row["direction"] == StockMovement.DIR_IN else -val
    sub_1106 = sum(sub_1106_by_item.values())

    # Fix-16: Per-dimension reconciliation (1101, 1102, 1103, 1104, 1106, 2101)
    detail_mismatches: list[dict[str, Any]] = []

    gl_1104_dim = _ledger_dim_net_debit(fiscal_year, "1104")
    for pid in sorted(set(gl_1104_dim.keys()) | set(sub_ar_by_party.keys())):
        gl_v = gl_1104_dim.get(pid, 0)
        sub_v = sub_ar_by_party.get(pid, 0)
        if gl_v != sub_v:
            detail_mismatches.append(
                {"code": "1104", "dimension_type": "party", "dimension_id": pid, "ledger": gl_v, "subledger": sub_v, "diff": gl_v - sub_v}
            )

    gl_2101_dim = _ledger_dim_net_debit(fiscal_year, "2101")
    for pid in sorted(set(gl_2101_dim.keys()) | set(sub_ap_by_party.keys())):
        gl_v = -gl_2101_dim.get(pid, 0)
        sub_v = sub_ap_by_party.get(pid, 0)
        if gl_v != sub_v:
            detail_mismatches.append(
                {"code": "2101", "dimension_type": "party", "dimension_id": pid, "ledger": gl_v, "subledger": sub_v, "diff": gl_v - sub_v}
            )

    gl_1106_dim = _ledger_dim_net_debit(fiscal_year, "1106")
    for iid in sorted(set(gl_1106_dim.keys()) | set(sub_1106_by_item.keys())):
        gl_v = gl_1106_dim.get(iid, 0)
        sub_v = sub_1106_by_item.get(iid, 0)
        if gl_v != sub_v:
            detail_mismatches.append(
                {"code": "1106", "dimension_type": "item", "dimension_id": iid, "ledger": gl_v, "subledger": sub_v, "diff": gl_v - sub_v}
            )

    for code, bucket, acc_type in (
        ("1101", CashMovement.BUCKET_SETTLED, FinancialAccount.TYPE_CASH),
        ("1102", CashMovement.BUCKET_SETTLED, FinancialAccount.TYPE_BANK),
        ("1103", CashMovement.BUCKET_IN_TRANSIT, None),
    ):
        gl_dim = _ledger_dim_net_debit(fiscal_year, code)
        sub_dim: dict[int, int] = defaultdict(int)
        cm_qs = CashMovement.objects.filter(business=business, bucket=bucket, effective_date__lte=end_dt)
        if acc_type is not None:
            cm_qs = cm_qs.filter(financial_account__account_type=acc_type)
        for row in cm_qs.values("financial_account_id", "direction").annotate(v=Sum("amount_rial")):
            val = int(row["v"] or 0)
            sub_dim[row["financial_account_id"]] += val if row["direction"] == CashMovement.DIR_IN else -val
        for fid in sorted(set(gl_dim.keys()) | set(sub_dim.keys())):
            gl_v = gl_dim.get(fid, 0)
            sub_v = sub_dim.get(fid, 0)
            if gl_v != sub_v:
                detail_mismatches.append(
                    {"code": code, "dimension_type": "financial_account", "dimension_id": fid, "ledger": gl_v, "subledger": sub_v, "diff": gl_v - sub_v}
                )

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
        "detail_mismatches": detail_mismatches,
        "all_reconciled": all(it.is_reconciled for it in items) and not detail_mismatches,
    }

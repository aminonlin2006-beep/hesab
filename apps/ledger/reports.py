"""Read-only ledger reports scoped strictly within a single FiscalYear (Section 14)."""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Sum

from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine

FINALIZED_ENTRY_STATUSES: tuple[str, ...] = (
    JournalEntry.STATUS_POSTED,
    JournalEntry.STATUS_REVERSED,
)


def _opening_not_posted(fiscal_year: FiscalYear) -> bool:
    opening_id = (
        FiscalYear.objects.filter(pk=fiscal_year.pk)
        .values_list("opening_entry_id", flat=True)
        .first()
    )
    if opening_id is not None:
        return False
    return FiscalYear.objects.filter(
        business=fiscal_year.business, end_date__lt=fiscal_year.start_date
    ).exists()


def _clamp_period_dates(
    fiscal_year: FiscalYear,
    date_from: datetime.date | None,
    date_to: datetime.date | None,
) -> tuple[datetime.date, datetime.date]:
    start = date_from or fiscal_year.start_date
    end = date_to or fiscal_year.end_date
    if start < fiscal_year.start_date or end > fiscal_year.end_date:
        raise ValidationError("بازه گزارش باید درون سال مالی انتخاب‌شده باشد.")
    if start > end:
        raise ValidationError("تاریخ شروع نمی‌تواند پس از تاریخ پایان باشد.")
    return start, end


def general_journal_report(
    *,
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    """General Journal (دفتر روزنامه) ordered by effective_date, number, id."""
    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    entries = list(
        JournalEntry.objects.filter(
            business=fiscal_year.business,
            fiscal_year=fiscal_year,
            status__in=FINALIZED_ENTRY_STATUSES,
            effective_date__gte=start,
            effective_date__lte=end,
        )
        .prefetch_related("lines__account")
        .order_by("effective_date", "number", "id")
    )
    total_debit = 0
    total_credit = 0
    for entry in entries:
        for line in entry.lines.all():
            total_debit += line.debit
            total_credit += line.credit

    return {
        "fiscal_year": fiscal_year,
        "date_from": start,
        "date_to": end,
        "display_currency": fiscal_year.business.display_currency,
        "status_scope": "قطعی و معکوس‌شده (بدون پیش‌نویس)",
        "opening_not_posted": _opening_not_posted(fiscal_year),
        "entries": entries,
        "total_debit": total_debit,
        "total_credit": total_credit,
    }


def account_turnover_report(
    *,
    fiscal_year: FiscalYear,
    account: Account,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    """General Ledger / Account Turnover (گردش و مانده حساب) within a single FiscalYear."""
    if account.business_id != fiscal_year.business_id:
        raise ValidationError("حساب متعلق به کسب‌وکار این سال مالی نیست.")

    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)

    # Opening within fiscal year before `start`
    opening_agg = JournalLine.objects.filter(
        journal_entry__business=fiscal_year.business,
        journal_entry__fiscal_year=fiscal_year,
        journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
        journal_entry__effective_date__gte=fiscal_year.start_date,
        journal_entry__effective_date__lt=start,
        account=account,
    ).aggregate(
        debit_sum=Sum("debit"),
        credit_sum=Sum("credit"),
    )
    opening_debit = int(opening_agg["debit_sum"] or 0)
    opening_credit = int(opening_agg["credit_sum"] or 0)
    opening_net_debit = opening_debit - opening_credit

    lines = list(
        JournalLine.objects.filter(
            journal_entry__business=fiscal_year.business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
            journal_entry__effective_date__gte=start,
            journal_entry__effective_date__lte=end,
            account=account,
        )
        .select_related("journal_entry")
        .order_by("journal_entry__effective_date", "journal_entry__number", "line_no", "id")
    )

    running_net_debit = opening_net_debit
    period_debit = 0
    period_credit = 0
    rows: list[dict[str, Any]] = []
    for line in lines:
        period_debit += line.debit
        period_credit += line.credit
        running_net_debit += line.debit - line.credit
        rows.append(
            {
                "entry_id": line.journal_entry_id,
                "entry_number": line.journal_entry.number,
                "effective_date": line.journal_entry.effective_date,
                "description": line.description or line.journal_entry.description,
                "debit": line.debit,
                "credit": line.credit,
                "running_debit": max(0, running_net_debit),
                "running_credit": max(0, -running_net_debit),
            }
        )

    ending_net_debit = opening_net_debit + period_debit - period_credit
    return {
        "fiscal_year": fiscal_year,
        "account": account,
        "date_from": start,
        "date_to": end,
        "display_currency": fiscal_year.business.display_currency,
        "status_scope": "قطعی و معکوس‌شده (بدون پیش‌نویس)",
        "opening_not_posted": _opening_not_posted(fiscal_year),
        "opening_debit": max(0, opening_net_debit),
        "opening_credit": max(0, -opening_net_debit),
        "period_debit": period_debit,
        "period_credit": period_credit,
        "ending_debit": max(0, ending_net_debit),
        "ending_credit": max(0, -ending_net_debit),
        "rows": rows,
    }


@dataclass(frozen=True)
class TrialBalanceRow:
    code: str
    name: str
    level: int
    opening_debit: int
    opening_credit: int
    period_debit: int
    period_credit: int
    ending_debit: int
    ending_credit: int


def trial_balance_report(
    *,
    fiscal_year: FiscalYear,
    level: int = Account.LEVEL_SUBSIDIARY,
    columns: int = 6,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    """Trial Balance (2-, 4-, or 6-column) at Group (1), General (2), or Subsidiary (3) level."""
    if level not in (Account.LEVEL_GROUP, Account.LEVEL_GENERAL, Account.LEVEL_SUBSIDIARY):
        raise ValidationError("سطح تراز آزمایشی باید ۱، ۲ یا ۳ باشد.")
    if columns not in (2, 4, 6):
        raise ValidationError("تعداد ستون تراز آزمایشی باید ۲، ۴ یا ۶ باشد.")

    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business

    accounts = list(
        Account.objects.filter(business=business).select_related("parent__parent").order_by("code")
    )
    by_id = {acc.id: acc for acc in accounts}

    def target_account_for_level(acc: Account) -> Account:
        curr = acc
        while curr.level > level and curr.parent_id is not None:
            curr = by_id[curr.parent_id]
        return curr

    opening_by_acc: dict[int, tuple[int, int]] = {}
    opening_qs = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
            journal_entry__effective_date__gte=fiscal_year.start_date,
            journal_entry__effective_date__lt=start,
        )
        .values("account_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )
    for item in opening_qs:
        target = target_account_for_level(by_id[item["account_id"]])
        prev_d, prev_c = opening_by_acc.get(target.id, (0, 0))
        opening_by_acc[target.id] = (prev_d + int(item["d"] or 0), prev_c + int(item["c"] or 0))

    period_by_acc: dict[int, tuple[int, int]] = {}
    period_qs = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
            journal_entry__effective_date__gte=start,
            journal_entry__effective_date__lte=end,
        )
        .values("account_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )
    for item in period_qs:
        target = target_account_for_level(by_id[item["account_id"]])
        prev_d, prev_c = period_by_acc.get(target.id, (0, 0))
        period_by_acc[target.id] = (prev_d + int(item["d"] or 0), prev_c + int(item["c"] or 0))

    rows: list[TrialBalanceRow] = []
    totals = {
        "opening_debit": 0,
        "opening_credit": 0,
        "period_debit": 0,
        "period_credit": 0,
        "ending_debit": 0,
        "ending_credit": 0,
    }

    for acc in accounts:
        if acc.level != level:
            continue
        op_raw_d, op_raw_c = opening_by_acc.get(acc.id, (0, 0))
        op_net = op_raw_d - op_raw_c
        op_d = max(0, op_net)
        op_c = max(0, -op_net)

        per_d, per_c = period_by_acc.get(acc.id, (0, 0))
        end_net = (op_d - op_c) + (per_d - per_c)
        end_d = max(0, end_net)
        end_c = max(0, -end_net)

        if op_d == op_c == per_d == per_c == end_d == end_c == 0:
            continue

        rows.append(
            TrialBalanceRow(
                code=acc.code,
                name=acc.name,
                level=acc.level,
                opening_debit=op_d,
                opening_credit=op_c,
                period_debit=per_d,
                period_credit=per_c,
                ending_debit=end_d,
                ending_credit=end_c,
            )
        )
        totals["opening_debit"] += op_d
        totals["opening_credit"] += op_c
        totals["period_debit"] += per_d
        totals["period_credit"] += per_c
        totals["ending_debit"] += end_d
        totals["ending_credit"] += end_c

    assert totals["opening_debit"] == totals["opening_credit"]
    assert totals["period_debit"] == totals["period_credit"]
    assert totals["ending_debit"] == totals["ending_credit"]

    return {
        "fiscal_year": fiscal_year,
        "level": level,
        "columns": columns,
        "date_from": start,
        "date_to": end,
        "display_currency": business.display_currency,
        "status_scope": "قطعی و معکوس‌شده (بدون پیش‌نویس)",
        "opening_not_posted": _opening_not_posted(fiscal_year),
        "rows": rows,
        "totals": totals,
    }

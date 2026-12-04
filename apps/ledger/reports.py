"""Read-only ledger reports scoped strictly within a single FiscalYear (Section 14)."""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Q, Sum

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
    dimension_type: str = ""
    dimension_id: int | None = None
    dimension_name: str = ""
    account_id: int | None = None
    account_level: int | None = None


def _p20_q() -> Q:
    return (
        Q(journal_entry__entry_role=JournalEntry.ROLE_OPENING)
        | Q(journal_entry__rule_code="P-20")
        | Q(journal_entry__reversed_entry__entry_role=JournalEntry.ROLE_OPENING)
    )


def _closing_q() -> Q:
    return Q(journal_entry__entry_role=JournalEntry.ROLE_CLOSING) | Q(
        journal_entry__reversed_entry__entry_role=JournalEntry.ROLE_CLOSING
    )


def _virtual_opening_by_account_dim(
    fiscal_year: FiscalYear,
) -> dict[tuple[int, str, int | None], tuple[int, int]]:
    """Compute virtual opening balances from prior fiscal year when P-20 is not posted (Fix-17)."""
    if fiscal_year.opening_entry_id is not None:
        return {}
    prev_fy = (
        FiscalYear.objects.filter(
            business=fiscal_year.business, end_date__lt=fiscal_year.start_date
        )
        .order_by("-end_date")
        .first()
    )
    if prev_fy is None:
        return {}

    res: dict[tuple[int, str, int | None], tuple[int, int]] = _virtual_opening_by_account_dim(prev_fy)
    qs = (
        JournalLine.objects.filter(
            journal_entry__business=fiscal_year.business,
            journal_entry__fiscal_year=prev_fy,
            journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
        )
        .exclude(_closing_q())
        .values("account_id", "account__code", "dimension_type", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )
    pl_net = 0
    for row in qs:
        d_val = int(row["d"] or 0)
        c_val = int(row["c"] or 0)
        code = row["account__code"] or ""
        if code[:1] in ("4", "5", "6"):
            pl_net += d_val - c_val
            continue
        key = (row["account_id"], row["dimension_type"] or "", row["dimension_id"])
        pd, pc = res.get(key, (0, 0))
        res[key] = (pd + d_val, pc + c_val)

    if pl_net != 0:
        acc_3103 = Account.objects.filter(
            business=fiscal_year.business, code="3103"
        ).first()
        if acc_3103 is not None:
            k3103 = (acc_3103.id, "", None)
            pd, pc = res.get(k3103, (0, 0))
            res[k3103] = (pd + max(0, pl_net), pc + max(0, -pl_net))
    return res


def trial_balance_report(
    *,
    fiscal_year: FiscalYear,
    level: int = Account.LEVEL_SUBSIDIARY,
    columns: int = 6,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    include_closing: bool = False,
) -> dict[str, Any]:
    """Trial Balance (2-, 4-, or 6-column) at Group (1), General (2), Subsidiary (3), or Tafsili (4) level (Fix-17)."""
    if level not in (Account.LEVEL_GROUP, Account.LEVEL_GENERAL, Account.LEVEL_SUBSIDIARY, 4):
        raise ValidationError("سطح تراز آزمایشی باید ۱، ۲، ۳ یا ۴ باشد.")
    if columns not in (2, 4, 6):
        raise ValidationError("تعداد ستون تراز آزمایشی باید ۲، ۴ یا ۶ باشد.")

    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business

    accounts = list(
        Account.objects.filter(business=business).select_related("parent__parent").order_by("code")
    )
    by_id = {acc.id: acc for acc in accounts}

    def target_account_for_level(acc: Account) -> Account:
        if level == 4:
            return acc
        curr = acc
        while curr.level > level and curr.parent_id is not None:
            curr = by_id[curr.parent_id]
        return curr

    base_qs = JournalLine.objects.filter(
        journal_entry__business=business,
        journal_entry__fiscal_year=fiscal_year,
        journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
    )
    if not include_closing:
        base_qs = base_qs.exclude(_closing_q())

    opening_by_key: dict[tuple[int, str, int | None], tuple[int, int]] = {}

    # P-20 opening entry in this fiscal_year -> always goes to Opening column
    p20_qs = list(
        base_qs.filter(_p20_q())
        .values("account_id", "dimension_type", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )
    for item in p20_qs:
        target = target_account_for_level(by_id[item["account_id"]])
        key = (
            target.id,
            (item["dimension_type"] or "") if level == 4 else "",
            item["dimension_id"] if level == 4 else None,
        )
        pd, pc = opening_by_key.get(key, (0, 0))
        opening_by_key[key] = (pd + int(item["d"] or 0), pc + int(item["c"] or 0))

    if not p20_qs and fiscal_year.opening_entry_id is None:
        for (acc_id, dt, did), (d_val, c_val) in _virtual_opening_by_account_dim(fiscal_year).items():
            target = target_account_for_level(by_id[acc_id])
            key = (target.id, dt if level == 4 else "", did if level == 4 else None)
            pd, pc = opening_by_key.get(key, (0, 0))
            opening_by_key[key] = (pd + d_val, pc + c_val)

    # Turnover strictly before `start` (excluding P-20) -> goes to Opening column
    pre_qs = (
        base_qs.exclude(_p20_q())
        .filter(
            journal_entry__effective_date__gte=fiscal_year.start_date,
            journal_entry__effective_date__lt=start,
        )
        .values("account_id", "dimension_type", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )
    for item in pre_qs:
        target = target_account_for_level(by_id[item["account_id"]])
        key = (
            target.id,
            (item["dimension_type"] or "") if level == 4 else "",
            item["dimension_id"] if level == 4 else None,
        )
        pd, pc = opening_by_key.get(key, (0, 0))
        opening_by_key[key] = (pd + int(item["d"] or 0), pc + int(item["c"] or 0))

    # Period turnover [start, end] (excluding P-20!)
    period_by_key: dict[tuple[int, str, int | None], tuple[int, int]] = {}
    period_qs = (
        base_qs.exclude(_p20_q())
        .filter(
            journal_entry__effective_date__gte=start,
            journal_entry__effective_date__lte=end,
        )
        .values("account_id", "dimension_type", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )
    for item in period_qs:
        target = target_account_for_level(by_id[item["account_id"]])
        key = (
            target.id,
            (item["dimension_type"] or "") if level == 4 else "",
            item["dimension_id"] if level == 4 else None,
        )
        pd, pc = period_by_key.get(key, (0, 0))
        period_by_key[key] = (pd + int(item["d"] or 0), pc + int(item["c"] or 0))

    dim_names: dict[tuple[str, int], str] = {}
    if level == 4:
        from apps.commerce.models import Party
        from apps.inventory.models import Item
        from apps.treasury.models import FinancialAccount

        for p in Party.objects.filter(business=business).values("id", "name"):
            dim_names[("party", p["id"])] = p["name"]
        for fa in FinancialAccount.objects.filter(business=business).values("id", "name"):
            dim_names[("cash_account", fa["id"])] = fa["name"]
            dim_names[("bank_account", fa["id"])] = fa["name"]
        for it in Item.objects.filter(business=business).values("id", "name"):
            dim_names[("item", it["id"])] = it["name"]

    rows: list[TrialBalanceRow] = []
    totals = {
        "opening_debit": 0,
        "opening_credit": 0,
        "period_debit": 0,
        "period_credit": 0,
        "ending_debit": 0,
        "ending_credit": 0,
    }

    all_keys = set(opening_by_key.keys()) | set(period_by_key.keys())
    if level != 4:
        ordered_keys = [(acc.id, "", None) for acc in accounts if acc.level == level]
    else:
        ordered_keys = sorted(
            all_keys,
            key=lambda k: (by_id[k[0]].code, k[1], k[2] or 0),
        )

    for key in ordered_keys:
        acc_id, dt, did = key
        acc = by_id[acc_id]
        op_raw_d, op_raw_c = opening_by_key.get(key, (0, 0))
        op_net = op_raw_d - op_raw_c
        op_d = max(0, op_net)
        op_c = max(0, -op_net)

        per_d, per_c = period_by_key.get(key, (0, 0))
        end_net = (op_d - op_c) + (per_d - per_c)
        end_d = max(0, end_net)
        end_c = max(0, -end_net)

        if op_d == op_c == per_d == per_c == end_d == end_c == 0:
            continue

        d_name = dim_names.get((dt, did), "") if (dt and did is not None) else ""
        row_name = f"{acc.name} — {d_name}" if d_name else acc.name
        rows.append(
            TrialBalanceRow(
                code=acc.code,
                name=row_name,
                level=level,
                opening_debit=op_d,
                opening_credit=op_c,
                period_debit=per_d,
                period_credit=per_c,
                ending_debit=end_d,
                ending_credit=end_c,
                dimension_type=dt,
                dimension_id=did,
                dimension_name=d_name,
                account_id=acc.id,
                account_level=acc.level,
            )
        )
        totals["opening_debit"] += op_d
        totals["opening_credit"] += op_c
        totals["period_debit"] += per_d
        totals["period_credit"] += per_c
        totals["ending_debit"] += end_d
        totals["ending_credit"] += end_c

    if (
        totals["opening_debit"] != totals["opening_credit"]
        or totals["period_debit"] != totals["period_credit"]
        or totals["ending_debit"] != totals["ending_credit"]
    ):
        raise ValidationError("تراز آزمایشی متوازن نیست؛ مغایرت در مانده‌ها یا گردش وجود دارد.")

    return {
        "fiscal_year": fiscal_year,
        "level": level,
        "columns": columns,
        "include_closing": include_closing,
        "date_from": start,
        "date_to": end,
        "display_currency": business.display_currency,
        "status_scope": "قطعی و معکوس‌شده (بدون پیش‌نویس)",
        "opening_not_posted": _opening_not_posted(fiscal_year),
        "rows": rows,
        "totals": totals,
    }

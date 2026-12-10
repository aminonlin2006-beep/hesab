"""Batch 5-C2: Profit per posted sales invoice (sales minus COGS from journal entries + P-17)."""

from __future__ import annotations

import datetime
from collections import defaultdict
from fractions import Fraction
from typing import Any

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET

from apps.commerce.models import Invoice, ProvisionalCostSettlement
from apps.core.context_processors import get_request_business
from apps.core.listing import fa_date, fa_money, fa_number, section
from apps.core.permissions import PERM_VIEW_PROFIT_COST
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import format_jalali, round_half_up_abs
from apps.ledger.models import FiscalYear, JournalLine
from apps.reporting.exporters import export_report_bytes
from apps.reporting.services import (
    STATUS_SCOPE_POSTED,
    _clamp_period_dates,
    _provisional_profit_state,
    _report_meta,
)
from apps.reporting.views import _resolve_fy_and_dates


def _margin_pct(profit: int, net_sales: int) -> int | None:
    if net_sales <= 0:
        return None
    mag = round_half_up_abs(Fraction(abs(profit) * 100, net_sales))
    return -mag if profit < 0 else mag


def invoice_profit_report(
    *,
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    """Compute per-invoice net sales, COGS (from 5101 journal lines + P-17 settlements), and profit."""
    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business

    invoices = list(
        Invoice.objects.filter(
            business=business,
            fiscal_year=fiscal_year,
            status=Invoice.STATUS_POSTED,
            invoice_type=Invoice.TYPE_SALES,
            effective_date__gte=start,
            effective_date__lte=end,
        )
        .select_related("party")
        .order_by("effective_date", "number", "id")
    )

    entry_ids = [inv.journal_entry_id for inv in invoices if inv.journal_entry_id]
    inv_ids = [inv.id for inv in invoices]

    sales_by_entry: dict[int, int] = defaultdict(int)
    cogs_by_entry: dict[int, int] = defaultdict(int)
    if entry_ids:
        jl_rows = (
            JournalLine.objects.filter(
                journal_entry_id__in=entry_ids,
                account__code__regex=r"^(41|42|5101)",
            )
            .values("journal_entry_id", "account__code")
            .annotate(d=Sum("debit"), c=Sum("credit"))
        )
        for jr in jl_rows:
            je_id = jr["journal_entry_id"]
            code = jr["account__code"]
            d = int(jr["d"] or 0)
            c = int(jr["c"] or 0)
            if code.startswith(("41", "42")):
                sales_by_entry[je_id] += c - d
            elif code == "5101":
                cogs_by_entry[je_id] += d - c

    p17_by_inv: dict[int, int] = defaultdict(int)
    if inv_ids:
        p17_rows = (
            ProvisionalCostSettlement.objects.filter(
                business=business,
                sale_line__invoice_id__in=inv_ids,
                status=ProvisionalCostSettlement.STATUS_ACTIVE,
            )
            .values("sale_line__invoice_id")
            .annotate(diff=Sum("diff_rial"))
        )
        for pr in p17_rows:
            p17_by_inv[pr["sale_line__invoice_id"]] += int(pr["diff"] or 0)

    rows: list[dict[str, Any]] = []
    total_net_sales = 0
    total_cogs = 0

    for inv in invoices:
        if inv.journal_entry_id:
            net_sales = sales_by_entry.get(inv.journal_entry_id, 0)
            cogs = cogs_by_entry.get(inv.journal_entry_id, 0) + p17_by_inv.get(inv.id, 0)
        else:
            net_sales = int(inv.net_total_rial)
            cogs = int(inv.total_cost_rial) + p17_by_inv.get(inv.id, 0)
        profit = net_sales - cogs
        total_net_sales += net_sales
        total_cogs += cogs
        rows.append(
            {
                "invoice": inv,
                "invoice_id": inv.id,
                "number": inv.number,
                "effective_date": inv.effective_date,
                "party_name": inv.party.name,
                "net_sales_rial": net_sales,
                "cogs_rial": cogs,
                "profit_rial": profit,
                "margin_pct": _margin_pct(profit, net_sales),
                "is_provisional": inv.is_provisional_cost,
            }
        )

    total_profit = total_net_sales - total_cogs
    has_provisional_warning, _uncovered = _provisional_profit_state(business)
    meta = _report_meta(
        fiscal_year,
        date_from=start,
        date_to=end,
        status_scope=STATUS_SCOPE_POSTED,
        unofficial=True,
    )
    return {
        **meta,
        "rows": rows,
        "total_net_sales": total_net_sales,
        "total_cogs": total_cogs,
        "total_profit": total_profit,
        "total_margin_pct": _margin_pct(total_profit, total_net_sales),
        "has_provisional_profit_warning": has_provisional_warning,
    }


@login_required
@require_GET
def invoice_profit_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_VIEW_PROFIT_COST,
        resource_type="Report",
        ip_address=ip_addr,
        action_label="invoice_profit",
    )

    fiscal_years, fy, date_from, date_to, error, raw_from, raw_to = _resolve_fy_and_dates(request, business)
    report = None
    if fy and not error:
        try:
            report = invoice_profit_report(fiscal_year=fy, date_from=date_from, date_to=date_to)
        except ValidationError as exc:
            error = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)

    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and report is not None:
        headers = ["تاریخ", "شماره فاکتور", "شخص", "فروش خالص (ریال)", "بهای تمام‌شده (ریال)", "سود (ریال)"]
        export_rows = [
            [
                format_jalali(r["effective_date"], persian_digits=False),
                r["number"] or "",
                r["party_name"],
                r["net_sales_rial"],
                r["cogs_rial"],
                r["profit_rial"],
            ]
            for r in report["rows"]
        ]
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key="invoice_profit",
            file_format=export_fmt,
            headers=headers,
            rows=export_rows,
            ip_address=ip_addr,
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="invoice_profit.{ext}"'
        return resp

    unit = business.display_currency
    display_rows = []
    if report is not None:
        for r in report["rows"]:
            display_rows.append(
                {
                    **r,
                    "date_fa": fa_date(r["effective_date"]),
                    "number_fa": fa_number(r["number"]),
                    "net_sales_fa": fa_money(r["net_sales_rial"], unit),
                    "cogs_fa": fa_money(r["cogs_rial"], unit),
                    "profit_fa": fa_money(r["profit_rial"], unit),
                    "margin_fa": f"{fa_number(r['margin_pct'])}٪" if r["margin_pct"] is not None else "—",
                }
            )

    # Phase 4 (UI redesign §5.2): paginate the per-invoice table (50/page);
    # the Excel export above still covers every row, and the footer totals
    # below still come from the full report, not from the page.
    pagination = None
    if report is not None:
        from apps.core.listing import paginate_list

        display_page, pagination = paginate_list(request, display_rows)
        display_rows = list(display_page.object_list)

    return render(
        request,
        "reporting/invoice_profit.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "error": error,
            "report": report,
            "display_rows": display_rows,
            "pagination": pagination,
            "unofficial_banner": report["unofficial_banner"] if report else "",
            "section": section("reports"),
        },
    )

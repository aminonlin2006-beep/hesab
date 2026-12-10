"""Batch 5-C2: Month-by-month comparison of sales, purchases, and profit vs previous fiscal year."""

from __future__ import annotations

from typing import Any

import jdatetime
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET

from apps.commerce.models import Invoice
from apps.core.context_processors import get_request_business
from apps.core.listing import fa_money, section
from apps.core.permissions import PERM_VIEW_PROFIT_COST
from apps.core.services import extract_client_ip, require_business_permission
from apps.ledger.models import FiscalYear, JournalEntry, JournalLine
from apps.reporting.services import (
    FINALIZED_ENTRY_STATUSES,
    JALALI_MONTH_NAMES,
    STATUS_SCOPE_GL,
    _report_meta,
)
from apps.reporting.views import _resolve_fy_and_dates


def _monthly_totals(fiscal_year: FiscalYear) -> dict[int, dict[str, int]]:
    """Compute monthly (Jalali 1..12) net sales, net purchases, and net profit for a fiscal year."""
    business = fiscal_year.business
    buckets: dict[int, dict[str, int]] = {
        m: {"sales": 0, "purchase": 0, "profit": 0} for m in range(1, 13)
    }

    invoices = Invoice.objects.filter(
        business=business,
        fiscal_year=fiscal_year,
        status=Invoice.STATUS_POSTED,
        invoice_type__in=(
            Invoice.TYPE_SALES,
            Invoice.TYPE_SALES_RETURN,
            Invoice.TYPE_PURCHASE,
            Invoice.TYPE_PURCHASE_RETURN,
        ),
    ).values_list("effective_date", "invoice_type", "net_total_rial")

    for eff_date, inv_type, net_total in invoices:
        month = jdatetime.date.fromgregorian(date=eff_date).month
        amt = int(net_total or 0)
        if inv_type == Invoice.TYPE_SALES:
            buckets[month]["sales"] += amt
        elif inv_type == Invoice.TYPE_SALES_RETURN:
            buckets[month]["sales"] -= amt
        elif inv_type == Invoice.TYPE_PURCHASE:
            buckets[month]["purchase"] += amt
        elif inv_type == Invoice.TYPE_PURCHASE_RETURN:
            buckets[month]["purchase"] -= amt

    jlines = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=FINALIZED_ENTRY_STATUSES,
            account__code__regex=r"^[456]",
        )
        .exclude(
            Q(journal_entry__entry_role=JournalEntry.ROLE_CLOSING)
            | Q(journal_entry__reversed_entry__entry_role=JournalEntry.ROLE_CLOSING)
        )
        .values_list("journal_entry__effective_date", "account__code", "debit", "credit")
    )

    for eff_date, code, debit, credit in jlines:
        month = jdatetime.date.fromgregorian(date=eff_date).month
        d = int(debit or 0)
        c = int(credit or 0)
        if code.startswith("4"):
            buckets[month]["profit"] += c - d
        elif code.startswith(("5", "6")):
            buckets[month]["profit"] -= d - c

    return buckets


def yoy_comparison_report(*, fiscal_year: FiscalYear) -> dict[str, Any]:
    """Compare current fiscal year against the immediately preceding fiscal year, month by month."""
    business = fiscal_year.business
    prev_fy = (
        FiscalYear.objects.filter(business=business, end_date__lt=fiscal_year.start_date)
        .order_by("-end_date")
        .first()
    )
    meta = _report_meta(
        fiscal_year,
        date_from=fiscal_year.start_date,
        date_to=fiscal_year.end_date,
        status_scope=f"{STATUS_SCOPE_GL} — بدون سند بستن حساب‌ها",
        unofficial=True,
    )
    if prev_fy is None:
        return {
            **meta,
            "prev_fiscal_year": None,
            "has_previous": False,
            "rows": [],
            "totals": None,
        }

    curr_months = _monthly_totals(fiscal_year)
    prev_months = _monthly_totals(prev_fy)

    rows: list[dict[str, Any]] = []
    totals = {
        "curr_sales": 0,
        "prev_sales": 0,
        "curr_purchase": 0,
        "prev_purchase": 0,
        "curr_profit": 0,
        "prev_profit": 0,
    }

    for m in range(1, 13):
        cm = curr_months[m]
        pm = prev_months[m]
        totals["curr_sales"] += cm["sales"]
        totals["prev_sales"] += pm["sales"]
        totals["curr_purchase"] += cm["purchase"]
        totals["prev_purchase"] += pm["purchase"]
        totals["curr_profit"] += cm["profit"]
        totals["prev_profit"] += pm["profit"]
        rows.append(
            {
                "month": m,
                "month_name": JALALI_MONTH_NAMES[m],
                "curr_sales": cm["sales"],
                "prev_sales": pm["sales"],
                "sales_diff": cm["sales"] - pm["sales"],
                "curr_purchase": cm["purchase"],
                "prev_purchase": pm["purchase"],
                "purchase_diff": cm["purchase"] - pm["purchase"],
                "curr_profit": cm["profit"],
                "prev_profit": pm["profit"],
                "profit_diff": cm["profit"] - pm["profit"],
            }
        )

    totals["sales_diff"] = totals["curr_sales"] - totals["prev_sales"]
    totals["purchase_diff"] = totals["curr_purchase"] - totals["prev_purchase"]
    totals["profit_diff"] = totals["curr_profit"] - totals["prev_profit"]

    return {
        **meta,
        "prev_fiscal_year": prev_fy,
        "has_previous": True,
        "rows": rows,
        "totals": totals,
    }


@login_required
@require_GET
def yoy_comparison_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_PROFIT_COST,
        resource_type="Report",
        ip_address=extract_client_ip(request),
        action_label="yoy_comparison",
    )

    fiscal_years, fy, _date_from, _date_to, error, _raw_from, _raw_to = _resolve_fy_and_dates(
        request, business
    )
    report = yoy_comparison_report(fiscal_year=fy) if fy and not error else None

    # Phase 3 (UI redesign §3): Excel export of the month-by-month table.
    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and report is not None and report["has_previous"]:
        from apps.reporting.exporters import export_report_bytes

        curr_name = report["fiscal_year"].name
        prev_name = report["prev_fiscal_year"].name
        headers = [
            "ماه",
            f"فروش ({curr_name})",
            f"فروش ({prev_name})",
            f"خرید ({curr_name})",
            f"خرید ({prev_name})",
            f"سود ({curr_name})",
            f"سود ({prev_name})",
        ]
        export_rows = [
            [
                r["month_name"],
                r["curr_sales"],
                r["prev_sales"],
                r["curr_purchase"],
                r["prev_purchase"],
                r["curr_profit"],
                r["prev_profit"],
            ]
            for r in report["rows"]
        ]
        t = report["totals"]
        export_rows.append(
            ["جمع سال", t["curr_sales"], t["prev_sales"], t["curr_purchase"], t["prev_purchase"], t["curr_profit"], t["prev_profit"]]
        )
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key="yoy_comparison",
            file_format=export_fmt,
            headers=headers,
            rows=export_rows,
            requires_profit_perm=True,
            ip_address=extract_client_ip(request),
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="yoy_comparison.{ext}"'
        return resp

    unit = business.display_currency
    display_rows = []
    display_totals = None
    if report and report["has_previous"]:
        for r in report["rows"]:
            display_rows.append(
                {
                    **r,
                    "curr_sales_fa": fa_money(r["curr_sales"], unit),
                    "prev_sales_fa": fa_money(r["prev_sales"], unit),
                    "curr_purchase_fa": fa_money(r["curr_purchase"], unit),
                    "prev_purchase_fa": fa_money(r["prev_purchase"], unit),
                    "curr_profit_fa": fa_money(r["curr_profit"], unit),
                    "prev_profit_fa": fa_money(r["prev_profit"], unit),
                }
            )
        t = report["totals"]
        display_totals = {
            "curr_sales_fa": fa_money(t["curr_sales"], unit),
            "prev_sales_fa": fa_money(t["prev_sales"], unit),
            "curr_purchase_fa": fa_money(t["curr_purchase"], unit),
            "prev_purchase_fa": fa_money(t["prev_purchase"], unit),
            "curr_profit_fa": fa_money(t["curr_profit"], unit),
            "prev_profit_fa": fa_money(t["prev_profit"], unit),
        }

    return render(
        request,
        "reporting/yoy_comparison.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "error": error,
            "report": report,
            "display_rows": display_rows,
            "display_totals": display_totals,
            "unofficial_banner": report["unofficial_banner"] if report else "",
            "section": section("reports"),
        },
    )

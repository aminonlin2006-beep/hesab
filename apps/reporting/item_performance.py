"""Batch 5-C2: Top-selling (by qty & amount) and stagnant (in-stock with zero sales) items."""

from __future__ import annotations

import datetime
from collections import defaultdict
from typing import Any

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Max, Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET

from apps.commerce.models import Invoice, InvoiceLine
from apps.core.context_processors import get_request_business
from apps.core.listing import fa_date, fa_money, fa_number, section
from apps.core.types import format_jalali
from apps.core.permissions import PERM_VIEW_PROFIT_COST, PERM_VIEW_REPORTS
from apps.core.services import (
    extract_client_ip,
    has_business_permission,
    require_business_permission,
)
from apps.inventory.models import Item, StockBalance
from apps.ledger.models import FiscalYear
from apps.reporting.services import STATUS_SCOPE_POSTED, _clamp_period_dates, _report_meta
from apps.reporting.views import _resolve_fy_and_dates


def item_performance_report(
    *,
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    sort_by: str = "amount",
) -> dict[str, Any]:
    """Return top-selling items (sortable by amount or qty) and stagnant in-stock items."""
    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business

    lines = list(
        InvoiceLine.objects.filter(
            invoice__business=business,
            invoice__status=Invoice.STATUS_POSTED,
            invoice__invoice_type__in=(Invoice.TYPE_SALES, Invoice.TYPE_SALES_RETURN),
            invoice__effective_date__gte=start,
            invoice__effective_date__lte=end,
            item__isnull=False,
        )
        .select_related("invoice", "item")
        .order_by("id")
    )

    agg: dict[int, dict[str, Any]] = {}
    invoice_sets: dict[int, set[int]] = defaultdict(set)
    sold_item_ids: set[int] = set()

    for ln in lines:
        item = ln.item
        sign = 1 if ln.invoice.invoice_type == Invoice.TYPE_SALES else -1
        if ln.invoice.invoice_type == Invoice.TYPE_SALES:
            sold_item_ids.add(item.id)
            invoice_sets[item.id].add(ln.invoice_id)
        if item.id not in agg:
            agg[item.id] = {
                "item": item,
                "item_id": item.id,
                "code": item.code,
                "name": item.name,
                "unit": item.base_unit,
                "item_type": item.item_type,
                "net_qty_milli": 0,
                "net_sales_rial": 0,
                "invoice_count": 0,
            }
        agg[item.id]["net_qty_milli"] += sign * int(ln.qty_milli)
        agg[item.id]["net_sales_rial"] += sign * int(ln.net_amount_rial)

    for item_id, row in agg.items():
        row["invoice_count"] = len(invoice_sets[item_id])

    positive_rows = [
        r for r in agg.values() if r["net_qty_milli"] > 0 or r["net_sales_rial"] > 0
    ]
    top_by_amount = sorted(
        positive_rows, key=lambda r: (-r["net_sales_rial"], -r["net_qty_milli"], r["code"])
    )
    top_by_qty = sorted(
        positive_rows, key=lambda r: (-r["net_qty_milli"], -r["net_sales_rial"], r["code"])
    )
    top_selling = top_by_qty if sort_by == "qty" else top_by_amount

    # Stagnant: active goods items with positive total stock and zero sales in [start, end]
    stock_agg = (
        StockBalance.objects.filter(
            business=business,
            item__is_active=True,
            item__item_type=Item.TYPE_GOODS,
        )
        .values("item_id")
        .annotate(total_qty=Sum("qty_milli"), total_val=Sum("value_rial"))
    )
    stagnant_stock: dict[int, tuple[int, int]] = {}
    for s in stock_agg:
        qty = int(s["total_qty"] or 0)
        val = int(s["total_val"] or 0)
        if qty > 0 and s["item_id"] not in sold_item_ids:
            stagnant_stock[s["item_id"]] = (qty, val)

    stagnant_items: list[dict[str, Any]] = []
    if stagnant_stock:
        stagnant_ids = list(stagnant_stock.keys())
        last_sales = dict(
            InvoiceLine.objects.filter(
                invoice__business=business,
                invoice__status=Invoice.STATUS_POSTED,
                invoice__invoice_type=Invoice.TYPE_SALES,
                item_id__in=stagnant_ids,
            )
            .values("item_id")
            .annotate(last_date=Max("invoice__effective_date"))
            .values_list("item_id", "last_date")
        )
        items_by_id = {
            it.id: it for it in Item.objects.filter(id__in=stagnant_ids).order_by("code")
        }
        for item_id in sorted(
            stagnant_ids,
            key=lambda iid: (-stagnant_stock[iid][0], items_by_id[iid].code if iid in items_by_id else ""),
        ):
            it = items_by_id.get(item_id)
            if it is None:
                continue
            qty, val = stagnant_stock[item_id]
            stagnant_items.append(
                {
                    "item": it,
                    "item_id": it.id,
                    "code": it.code,
                    "name": it.name,
                    "unit": it.base_unit,
                    "stock_qty_milli": qty,
                    "stock_value_rial": val,
                    "last_sale_date": last_sales.get(it.id),
                }
            )

    meta = _report_meta(fiscal_year, date_from=start, date_to=end, status_scope=STATUS_SCOPE_POSTED)
    return {
        **meta,
        "sort_by": "qty" if sort_by == "qty" else "amount",
        "top_selling": top_selling,
        "top_by_amount": top_by_amount,
        "top_by_qty": top_by_qty,
        "stagnant_items": stagnant_items,
        "total_sales_rial": sum(r["net_sales_rial"] for r in top_selling),
    }


@login_required
@require_GET
def item_performance_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="Report",
        ip_address=ip_addr,
        action_label="item_performance",
    )
    can_view_cost = has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST)
    sort_by = request.GET.get("sort", "amount")
    if sort_by not in ("amount", "qty"):
        sort_by = "amount"

    fiscal_years, fy, date_from, date_to, error, raw_from, raw_to = _resolve_fy_and_dates(request, business)
    report = None
    if fy and not error:
        try:
            report = item_performance_report(
                fiscal_year=fy, date_from=date_from, date_to=date_to, sort_by=sort_by
            )
        except ValidationError as exc:
            error = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)

    # Phase 3 (UI redesign §3): Excel export of the top-selling table,
    # with the stagnant table stacked below it in the same sheet.
    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and report is not None:
        from apps.reporting.exporters import export_report_bytes

        headers = ["کد کالا", "نام کالا", "تعداد فروش (هزارم)", "تعداد فاکتور", "مبلغ فروش خالص (ریال)"]
        export_rows = [
            [r["code"], r["name"], r["net_qty_milli"], r["invoice_count"], r["net_sales_rial"]]
            for r in report["top_selling"]
        ]
        export_rows.append([])
        export_rows.append(["کالاهای راکد"])
        export_rows.append(["کد کالا", "نام کالا", "موجودی (هزارم)", "ارزش موجودی (ریال)", "آخرین فروش"])
        for s in report["stagnant_items"]:
            export_rows.append(
                [
                    s["code"],
                    s["name"],
                    s["stock_qty_milli"],
                    s["stock_value_rial"] if can_view_cost else "",
                    format_jalali(s["last_sale_date"], persian_digits=False)
                    if s["last_sale_date"]
                    else "هرگز فروخته نشده",
                ]
            )
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key="item_performance",
            file_format=export_fmt,
            headers=headers,
            rows=export_rows,
            ip_address=ip_addr,
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="item_performance.{ext}"'
        return resp

    unit = business.display_currency
    top_rows = []
    stagnant_rows = []
    if report is not None:
        for r in report["top_selling"]:
            top_rows.append(
                {
                    **r,
                    "net_sales_fa": fa_money(r["net_sales_rial"], unit),
                    "invoice_count_fa": fa_number(r["invoice_count"]),
                }
            )
        for s in report["stagnant_items"]:
            stagnant_rows.append(
                {
                    **s,
                    "stock_value_fa": fa_money(s["stock_value_rial"], unit) if can_view_cost else "",
                    "last_sale_fa": fa_date(s["last_sale_date"]) if s["last_sale_date"] else "هرگز فروخته نشده",
                }
            )

    params_base = {}
    for k in ("fiscal_year", "date_from", "date_to"):
        if request.GET.get(k):
            params_base[k] = request.GET[k]
    from urllib.parse import urlencode

    sort_amount_url = "?" + urlencode({**params_base, "sort": "amount"})
    sort_qty_url = "?" + urlencode({**params_base, "sort": "qty"})

    # Phase 4 (UI redesign §5.2): paginate both long tables (50/page);
    # the Excel export above still covers every row.
    top_pagination = stagnant_pagination = None
    if report is not None:
        from apps.core.listing import paginate_list

        top_page, top_pagination = paginate_list(
            request, top_rows, page_param="page_top"
        )
        top_rows = list(top_page.object_list)
        stagnant_page, stagnant_pagination = paginate_list(
            request, stagnant_rows, page_param="page_stagnant"
        )
        stagnant_rows = list(stagnant_page.object_list)

    return render(
        request,
        "reporting/item_performance.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "error": error,
            "report": report,
            "top_rows": top_rows,
            "top_pagination": top_pagination,
            "stagnant_rows": stagnant_rows,
            "stagnant_pagination": stagnant_pagination,
            "can_view_cost": can_view_cost,
            "sort_by": sort_by,
            "sort_amount_url": sort_amount_url,
            "sort_qty_url": sort_qty_url,
            "hidden_params": [("sort", sort_by)],
            "section": section("reports"),
        },
    )

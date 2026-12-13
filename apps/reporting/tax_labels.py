"""Phase 11/15: VAT by frozen line label + period net.

Nothing is filed to سامانه مؤدیان. Amounts are the posted line net amounts
and their frozen tax; returns net against their side, reversed and draft
invoices are excluded, and the label/rate read are the ones frozen on the
line at posting time, never the item's current label or today's rate.

Input-credit allocation (تبصره‌های ۲ و ۳ مادهٔ ۸ قانون مالیات بر ارزش
افزوده): a purely exempt seller may not offset or reclaim purchase credit,
and a mixed seller may deduct only the input credit of taxable output.
The report allocates by the period ratio taxable sales ÷ total sales —
a transparent calculation method, labelled as such; direct inputs still
need accountant review before filing.
"""

from __future__ import annotations

import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from apps.commerce.models import Invoice, InvoiceLine, VatParameter
from apps.core.context_processors import get_request_business
from apps.core.listing import fa_money, fa_number, section
from apps.core.permissions import PERM_MANAGE_SETTINGS, PERM_VIEW_REPORTS
from apps.core.types import gregorian_to_jalali, normalize_digits, today_tehran
from apps.core.services import extract_client_ip, require_business_permission
from apps.inventory.models import Item
from apps.ledger.models import FiscalYear
from apps.reporting.services import STATUS_SCOPE_POSTED, _clamp_period_dates, _report_meta
from apps.reporting.views import _resolve_fy_and_dates

_SIDES = {
    "sales": (Invoice.TYPE_SALES, Invoice.TYPE_SALES_RETURN),
    "purchase": (Invoice.TYPE_PURCHASE, Invoice.TYPE_PURCHASE_RETURN),
}
_LABELS = [Item.TAX_TAXABLE, Item.TAX_EXEMPT, Item.TAX_UNKNOWN]
_LABEL_FA = dict(Item.TAX_LABEL_CHOICES)


def _shown_vat_rate(business):
    from apps.commerce.services import VAT_DEFAULT_RATE, VAT_DEFAULT_YEAR

    year = gregorian_to_jalali(today_tehran()).year
    stored = VatParameter.objects.filter(business=business, year=year).values_list("rate_percent", flat=True).first()
    if stored is not None:
        return stored
    return VAT_DEFAULT_RATE if year == VAT_DEFAULT_YEAR else None


def tax_label_report(
    *,
    fiscal_year: FiscalYear,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
) -> dict[str, Any]:
    start, end = _clamp_period_dates(fiscal_year, date_from, date_to)
    business = fiscal_year.business
    lines = (
        InvoiceLine.objects.filter(
            invoice__business=business,
            invoice__status=Invoice.STATUS_POSTED,
            invoice__effective_date__gte=start,
            invoice__effective_date__lte=end,
        )
        .select_related("invoice", "item")
        .order_by("id")
    )
    sides: dict[str, dict[str, dict[str, int]]] = {
        side: {label: {"line_count": 0, "net_rial": 0, "tax_rial": 0} for label in _LABELS}
        for side in _SIDES
    }
    unknown_items: dict[int, dict[str, Any]] = {}
    for ln in lines:
        inv_type = ln.invoice.invoice_type
        side = next((s for s, types in _SIDES.items() if inv_type in types), None)
        if side is None:
            continue
        sign = 1 if inv_type in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE) else -1
        label = ln.tax_label_snapshot if ln.tax_label_snapshot in _LABELS else Item.TAX_UNKNOWN
        bucket = sides[side][label]
        bucket["line_count"] += sign
        bucket["net_rial"] += sign * int(ln.net_amount_rial)
        bucket["tax_rial"] += sign * int(ln.tax_amount_rial)
        if label == Item.TAX_UNKNOWN and ln.item_id:
            row = unknown_items.setdefault(
                ln.item_id,
                {"item_id": ln.item_id, "code": ln.item.code, "name": ln.item.name,
                 "line_count": 0, "net_rial": 0},
            )
            row["line_count"] += sign
            row["net_rial"] += sign * int(ln.net_amount_rial)

    def _rows(side: str) -> list[dict[str, Any]]:
        return [
            {"label": label, "label_fa": _LABEL_FA[label], **sides[side][label]}
            for label in _LABELS
        ]

    sales_total = sum(r["net_rial"] for r in _rows("sales"))
    taxable_sales = sides["sales"][Item.TAX_TAXABLE]["net_rial"]
    output_tax = sum(r["tax_rial"] for r in _rows("sales"))
    input_credit = sum(r["tax_rial"] for r in _rows("purchase"))
    # Share of taxable output in the period, clamped to [0, 1]: returns can
    # push a bucket negative or above the total, and no sales at all means
    # no deductible share is established for the period.
    if sales_total > 0:
        share = min(max(Decimal(taxable_sales) / Decimal(sales_total), Decimal(0)), Decimal(1))
    else:
        share = Decimal(0)
    deductible_credit = int(
        (Decimal(abs(input_credit)) * share).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    )
    if input_credit < 0:
        deductible_credit = -deductible_credit
    meta = _report_meta(fiscal_year, date_from=start, date_to=end, status_scope=STATUS_SCOPE_POSTED)
    return {
        **meta,
        "sales_rows": _rows("sales"),
        "purchase_rows": _rows("purchase"),
        "sales_total_rial": sales_total,
        "purchase_total_rial": sum(r["net_rial"] for r in _rows("purchase")),
        "output_tax_rial": output_tax,
        "input_credit_rial": input_credit,
        "taxable_sales_share_bp": int(
            (share * 10_000).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        ),
        "deductible_input_credit_rial": deductible_credit,
        "nondeductible_input_credit_rial": input_credit - deductible_credit,
        "net_payable_rial": output_tax - deductible_credit,
        "unknown_items": sorted(unknown_items.values(), key=lambda r: r["code"]),
        "unknown_active_items": list(
            Item.objects.filter(business=business, is_active=True, tax_label=Item.TAX_UNKNOWN)
            .order_by("code")
            .values("id", "code", "name")
        ),
    }


@login_required
@require_http_methods(["GET", "POST"])
def tax_label_report_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS,
        resource_type="Report", ip_address=extract_client_ip(request),
        action_label="tax_labels",
    )
    if request.method == "POST":
        require_business_permission(
            request.user, business, PERM_MANAGE_SETTINGS,
            resource_type="VatParameter", ip_address=extract_client_ip(request),
            action_label="vat_rate_edit",
        )
        try:
            year = int(normalize_digits(request.POST.get("year", "")))
            rate = int(normalize_digits(request.POST.get("rate_percent", "")))
            if not (1300 <= year <= 1500 and 0 <= rate <= 100):
                raise ValueError
        except ValueError:
            messages.error(request, "سال و نرخ مالیات معتبر نیست.")
        else:
            VatParameter.objects.update_or_create(
                business=business, year=year, defaults={"rate_percent": rate}
            )
            messages.success(request, "نرخ مالیات سال ذخیره شد.")
        return redirect("reporting:tax_labels")
    fiscal_years, fy, date_from, date_to, error, raw_from, raw_to = _resolve_fy_and_dates(request, business)
    report = None
    if fy and not error:
        try:
            report = tax_label_report(fiscal_year=fy, date_from=date_from, date_to=date_to)
        except ValidationError as exc:
            error = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
    unit = business.display_currency
    if report is not None:
        for key in ("sales_rows", "purchase_rows"):
            for row in report[key]:
                row["net_fa"] = fa_money(row["net_rial"], unit)
                row["tax_fa"] = fa_money(row["tax_rial"], unit)
                row["line_count_fa"] = fa_number(row["line_count"])
        report["sales_total_fa"] = fa_money(report["sales_total_rial"], unit)
        report["purchase_total_fa"] = fa_money(report["purchase_total_rial"], unit)
        report["output_tax_fa"] = fa_money(report["output_tax_rial"], unit)
        report["input_credit_fa"] = fa_money(report["input_credit_rial"], unit)
        report["deductible_input_credit_fa"] = fa_money(
            report["deductible_input_credit_rial"], unit
        )
        report["nondeductible_input_credit_fa"] = fa_money(
            report["nondeductible_input_credit_rial"], unit
        )
        share_bp = report["taxable_sales_share_bp"]
        report["taxable_sales_share_fa"] = fa_number(
            f"{share_bp // 100}.{share_bp % 100:02d}".rstrip("0").rstrip(".")
        )
        report["net_payable_fa"] = fa_money(report["net_payable_rial"], unit)
        for row in report["unknown_items"]:
            row["net_fa"] = fa_money(row["net_rial"], unit)
            row["line_count_fa"] = fa_number(row["line_count"])
    return render(
        request,
        "reporting/tax_labels.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "error": error,
            "report": report,
            "hidden_params": [],
            "vat_year": gregorian_to_jalali(today_tehran()).year,
            # review 2026-12-13: show the stored rate as is (0 stays 0);
            # only the verified 1405 default fills a missing row.
            "vat_rate": _shown_vat_rate(business),
            "section": section("reports"),
        },
    )

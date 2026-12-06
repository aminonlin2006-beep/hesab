"""Batch 5-C2: Last posted sale/purchase price lookup for invoice form rows."""

from __future__ import annotations

from typing import Any

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_GET

from apps.commerce.models import Invoice, InvoiceLine
from apps.core.context_processors import get_request_business
from apps.core.listing import fa_date, fa_money
from apps.core.permissions import PERM_POST_DOCUMENT, PERM_VIEW_PROFIT_COST
from apps.core.services import (
    extract_client_ip,
    has_business_permission,
    require_business_permission,
)


def get_item_last_prices(
    *,
    business,
    item_id: int,
    party_id: int | None = None,
    include_purchase: bool = False,
) -> dict[str, Any]:
    """Return last posted sale price to the same person and (if permitted) last posted purchase price."""
    unit = business.display_currency
    result: dict[str, Any] = {
        "last_sale": None,
        "last_sale_text": "",
        "last_purchase": None,
        "last_purchase_text": "",
    }

    if party_id:
        sale_line = (
            InvoiceLine.objects.filter(
                invoice__business=business,
                invoice__status=Invoice.STATUS_POSTED,
                invoice__invoice_type=Invoice.TYPE_SALES,
                invoice__party_id=party_id,
                item_id=item_id,
            )
            .select_related("invoice", "item")
            .order_by("-invoice__effective_date", "-invoice__id", "-id")
            .first()
        )
        if sale_line is not None:
            price_rial = sale_line.display_unit_price_rial
            price_str = fa_money(price_rial, unit)
            date_str = fa_date(sale_line.invoice.effective_date)
            result["last_sale"] = {
                "price_rial": price_rial,
                "price": price_str,
                "date": date_str,
                "unit": sale_line.display_unit,
                "invoice_id": sale_line.invoice_id,
            }
            result["last_sale_text"] = f"آخرین فروش به همین شخص: {price_str} در تاریخ {date_str}"

    if include_purchase:
        purchase_line = (
            InvoiceLine.objects.filter(
                invoice__business=business,
                invoice__status=Invoice.STATUS_POSTED,
                invoice__invoice_type=Invoice.TYPE_PURCHASE,
                item_id=item_id,
            )
            .select_related("invoice", "item")
            .order_by("-invoice__effective_date", "-invoice__id", "-id")
            .first()
        )
        if purchase_line is not None:
            price_rial = purchase_line.display_unit_price_rial
            price_str = fa_money(price_rial, unit)
            date_str = fa_date(purchase_line.invoice.effective_date)
            result["last_purchase"] = {
                "price_rial": price_rial,
                "price": price_str,
                "date": date_str,
                "unit": purchase_line.display_unit,
                "invoice_id": purchase_line.invoice_id,
            }
            result["last_purchase_text"] = f"آخرین خرید: {price_str}"

    return result


@login_required
@require_GET
def item_last_price_view(request: HttpRequest) -> HttpResponse:
    """JSON endpoint: ?item_id=...&party_id=... -> last posted sale to party & last purchase."""
    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "کسب‌وکار فعال انتخاب نشده است."}, status=400)

    require_business_permission(
        request.user,
        business,
        PERM_POST_DOCUMENT,
        resource_type="Invoice",
        ip_address=extract_client_ip(request),
    )

    raw_item = (request.GET.get("item_id") or "").strip()
    if not raw_item.isdigit():
        return JsonResponse({"error": "کالا مشخص نشده است."}, status=400)

    raw_party = (request.GET.get("party_id") or "").strip()
    party_id = int(raw_party) if raw_party.isdigit() else None
    include_purchase = has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST)

    data = get_item_last_prices(
        business=business,
        item_id=int(raw_item),
        party_id=party_id,
        include_purchase=include_purchase,
    )
    return JsonResponse(data)

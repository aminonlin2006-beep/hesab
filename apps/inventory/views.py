"""Inventory views for Stage 3 & 4: Items, Kardex, and Stock Counts (P-15/P-16)."""

from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from apps.core.context_processors import get_request_business
from apps.core.permissions import PERM_ADD_ACCOUNT, PERM_POST_STOCK_COUNT, PERM_VIEW_REPORTS
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import format_jalali, jalali_to_gregorian, parse_qty_milli, parse_rial, today_tehran
from apps.inventory.models import (
    Item,
    StockBalance,
    StockCount,
    StockMovement,
    UnitConversion,
)
from apps.inventory.services import (
    StockCountLineInput,
    create_item,
    ensure_default_warehouse,
    post_stock_count,
    rebuild_stock_balance,
    update_item_negative_policy,
)
from apps.ledger.models import Account


@login_required
@require_http_methods(["GET", "POST"])
def item_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="Item", ip_address=ip_addr
    )
    ensure_default_warehouse(business)

    if request.method == "POST":
        action = request.POST.get("action", "create")
        try:
            if action == "policy":
                item = get_object_or_404(Item, pk=request.POST.get("item_id"), business=business)
                update_item_negative_policy(
                    item=item,
                    negative_stock_policy=request.POST.get("negative_stock_policy", Item.NEG_INHERIT),
                    reason=request.POST.get("reason", ""),
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"سیاست موجودی منفی «{item.name}» به‌روزرسانی شد.")
            elif action == "add_unit":
                require_business_permission(
                    request.user, business, PERM_ADD_ACCOUNT, resource_type="UnitConversion", ip_address=ip_addr
                )
                item = get_object_or_404(Item, pk=request.POST.get("item_id"), business=business)
                unit_name = (request.POST.get("unit_name") or "").strip()
                factor_milli = parse_qty_milli(request.POST.get("factor", "1"))
                if not unit_name or factor_milli <= 0:
                    raise ValidationError("نام واحد و ضریب مثبت الزامی است.")
                UnitConversion.objects.create(
                    item=item, unit_name=unit_name, factor_milli=factor_milli
                )
                messages.success(request, f"واحد «{unit_name}» برای «{item.name}» ثبت شد.")
            elif action == "edit":
                require_business_permission(
                    request.user, business, PERM_ADD_ACCOUNT, resource_type="Item", ip_address=ip_addr
                )
                item = get_object_or_404(Item, pk=request.POST.get("item_id"), business=business)
                item.name = (request.POST.get("name") or item.name).strip()
                item.barcode = (request.POST.get("barcode") or "").strip()
                item.default_sale_price = parse_rial(request.POST.get("default_sale_price", "0") or "0")
                item.is_active = request.POST.get("is_active", "on") == "on"
                item.save()
                messages.success(request, f"مشخصات «{item.name}» ویرایش شد.")
            else:
                sale_raw = (request.POST.get("default_sale_price") or "0").strip()
                sale_price = parse_rial(sale_raw) if sale_raw else 0
                rev_code = (request.POST.get("revenue_account_code") or "").strip() or None
                unit_name = (request.POST.get("alt_unit_name") or "").strip()
                alt_factor_raw = (request.POST.get("alt_unit_factor") or "").strip()
                conversions = []
                if unit_name and alt_factor_raw:
                    conversions.append((unit_name, parse_qty_milli(alt_factor_raw)))

                item = create_item(
                    business=business,
                    item_type=request.POST.get("item_type", Item.TYPE_GOODS),
                    code=request.POST.get("code", ""),
                    barcode=request.POST.get("barcode", ""),
                    name=request.POST.get("name", ""),
                    base_unit=request.POST.get("base_unit", "عدد"),
                    is_integer_only=request.POST.get("is_integer_only") == "on",
                    default_sale_price=sale_price,
                    revenue_account=rev_code,
                    negative_stock_policy=request.POST.get("negative_stock_policy", Item.NEG_INHERIT),
                    unit_conversions=conversions,
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"«{item.name}» با کد {item.code} ثبت شد.")
            return redirect("inventory:item_list")
        except (ValueError, ValidationError) as exc:
            messages.error(request, exc.message if hasattr(exc, "message") else str(exc))

    items = (
        Item.objects.filter(business=business)
        .select_related("revenue_account")
        .prefetch_related("unit_conversions", "stock_balances")
        .order_by("code")
    )
    pick_kardex = request.GET.get("pick") == "kardex"
    if pick_kardex:
        items = items.filter(item_type=Item.TYPE_GOODS)
    revenue_accounts = Account.objects.filter(
        business=business,
        is_postable=True,
        is_active=True,
    ).filter(code__regex=r"^4[12]").order_by("code")

    return render(
        request,
        "inventory/items.html",
        {
            "business": business,
            "items": items,
            "pick_kardex": pick_kardex,
            "revenue_accounts": revenue_accounts,
        },
    )


@login_required
@require_GET
def item_kardex_view(request: HttpRequest, item_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="Item",
        resource_id=str(item_id),
        ip_address=extract_client_ip(request),
    )

    item = get_object_or_404(Item, pk=item_id, business=business)
    wh = ensure_default_warehouse(business)
    bal = StockBalance.objects.filter(business=business, item=item, warehouse=wh).first()
    movements = list(
        StockMovement.objects.filter(business=business, item=item, warehouse=wh).order_by(
            "effective_date", "id"
        )
    )
    rebuild_info = rebuild_stock_balance(business=business, item=item, warehouse=wh)

    return render(
        request,
        "inventory/kardex.html",
        {
            "business": business,
            "item": item,
            "balance": bal,
            "movements": movements,
            "rebuild_info": rebuild_info,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def stock_count_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="StockCount", ip_address=ip_addr
    )
    wh = ensure_default_warehouse(business)

    if request.method == "POST":
        require_business_permission(
            request.user, business, PERM_POST_STOCK_COUNT, resource_type="StockCount", ip_address=ip_addr
        )
        try:
            eff_date = jalali_to_gregorian(request.POST.get("effective_date_jalali", ""))
            item_ids = request.POST.getlist("item_id")
            counted_vals = request.POST.getlist("counted_qty")
            unit_vals = request.POST.getlist("unit_valuation")
            line_inputs: list[StockCountLineInput] = []
            for it_id, c_raw, u_raw in zip(item_ids, counted_vals, unit_vals):
                if not it_id or not c_raw.strip():
                    continue
                c_qty = parse_qty_milli(c_raw)
                u_val = parse_rial(u_raw) if u_raw.strip() else None
                line_inputs.append(
                    StockCountLineInput(
                        item=int(it_id),
                        counted_qty_milli=c_qty,
                        unit_valuation_rial=u_val,
                    )
                )
            sc = post_stock_count(
                business=business,
                effective_date=eff_date,
                lines=line_inputs,
                actor=request.user,
                warehouse=wh,
                description=request.POST.get("description", "شمارش انبار"),
                idempotency_key=request.POST.get("idempotency_key"),
                ip_address=ip_addr,
            )
            messages.success(request, f"سند شمارش شماره {sc.number} قطعی شد.")
            return redirect("inventory:stock_count_detail", count_id=sc.pk)
        except (ValueError, ValidationError) as exc:
            messages.error(request, exc.message if hasattr(exc, "message") else str(exc))

    counts = (
        StockCount.objects.filter(business=business)
        .select_related("warehouse", "fiscal_year", "journal_entry")
        .order_by("-effective_date", "-id")[:50]
    )
    goods_items = list(
        Item.objects.filter(
            business=business, item_type=Item.TYPE_GOODS, is_active=True
        ).order_by("code")
    )
    balances = {
        b.item_id: b
        for b in StockBalance.objects.filter(business=business, warehouse=wh)
    }
    item_rows = [{"item": it, "balance": balances.get(it.id)} for it in goods_items]

    return render(
        request,
        "inventory/counts.html",
        {
            "business": business,
            "counts": counts,
            "item_rows": item_rows,
            "default_date": format_jalali(today_tehran(), persian_digits=False),
            "idempotency_key": str(uuid.uuid4()),
        },
    )


@login_required
@require_GET
def stock_count_detail_view(request: HttpRequest, count_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="StockCount",
        resource_id=str(count_id),
        ip_address=extract_client_ip(request),
    )
    sc = get_object_or_404(
        StockCount.objects.select_related("warehouse", "fiscal_year", "journal_entry"),
        pk=count_id,
        business=business,
    )
    lines = list(sc.lines.select_related("item").order_by("line_no"))
    return render(
        request,
        "inventory/count_detail.html",
        {"business": business, "stock_count": sc, "lines": lines},
    )

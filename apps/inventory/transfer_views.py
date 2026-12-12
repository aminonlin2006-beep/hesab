"""Batch 5-C3 pages: warehouses and the transfer slip between them."""
from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.core.context_processors import get_request_business
from apps.core.listing import section
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_POST_DOCUMENT,
    PERM_REVERSE_DOCUMENT,
    PERM_VIEW_PROFIT_COST,
    PERM_VIEW_REPORTS,
)
from apps.core.services import extract_client_ip, has_business_permission, require_business_permission
from apps.core.types import to_persian_digits, format_jalali, jalali_to_gregorian, today_tehran
from apps.inventory.models import Item, StockBalance, StockTransfer, Warehouse
from apps.inventory.transfers import (
    TransferLineInput,
    active_warehouses,
    post_stock_transfer,
    reverse_stock_transfer,
    save_warehouse,
    warehouse_values,
)


def _business_or_redirect(request):
    business, _ = get_request_business(request)
    return business


@login_required
@require_http_methods(["GET", "POST"])
def warehouse_list_view(request: HttpRequest) -> HttpResponse:
    from apps.core.form_inputs import form_error_message

    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    ip_addr = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="Warehouse", ip_address=ip_addr)
    active_warehouses(business)  # makes sure the default one exists
    can_edit = has_business_permission(request.user, business, PERM_ADD_ACCOUNT)
    error_message = ""
    if request.method == "POST":
        try:
            target = None
            if (request.POST.get("warehouse_id") or "").isdigit():
                target = get_object_or_404(Warehouse, pk=int(request.POST["warehouse_id"]), business=business)
            wh = save_warehouse(
                business=business,
                actor=request.user,
                name=request.POST.get("name", ""),
                warehouse=target,
                is_active=(request.POST.get("is_active", "on") == "on") if target else True,
                make_default=request.POST.get("make_default") == "on",
                ip_address=ip_addr,
            )
            messages.success(request, f"«{wh.name}» ذخیره شد.")
            return redirect("inventory:warehouse_list")
        except (ValueError, ValidationError) as exc:
            error_message = form_error_message(exc)

    show_value = has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST)
    values = warehouse_values(business)
    rows = []
    for wh in Warehouse.objects.filter(business=business).order_by("-is_active", "-is_default", "name"):
        n, v = values.get(wh.id, (0, 0))
        rows.append({"wh": wh, "items": n, "value": v})
    editing = None
    if can_edit and (request.GET.get("edit") or "").isdigit():
        editing = Warehouse.objects.filter(business=business, pk=int(request.GET["edit"])).first()
    return render(
        request,
        "inventory/warehouses.html",
        {
            "business": business,
            "section": section("stock"),
            "rows": rows,
            "can_edit": can_edit,
            "show_value": show_value,
            "editing": editing,
            "error_message": error_message,
            "form_open": bool(error_message) or editing is not None,
            "posted_name": request.POST.get("name", "") if request.method == "POST" else "",
        },
    )


def _goods_rows(business, warehouses, data):
    """Goods with their stock in each warehouse, plus what was typed on the form."""
    goods = list(Item.objects.filter(business=business, item_type=Item.TYPE_GOODS, is_active=True).order_by("code"))
    stock: dict[int, dict[int, int]] = {}
    for b in StockBalance.objects.filter(business=business).exclude(qty_milli=0):
        stock.setdefault(b.item_id, {})[b.warehouse_id] = b.qty_milli
    typed = dict(zip(data.getlist("item_id"), data.getlist("qty"))) if data else {}
    names = {wh.id: wh.name for wh in warehouses}
    rows = []
    for it in goods:
        per = stock.get(it.id, {})
        rows.append(
            {
                "item": it,
                "per_wh": [(names[wid], q) for wid, q in per.items() if wid in names],
                "stock_json": {str(k): v for k, v in per.items()},
                "qty": typed.get(str(it.id), "")[:40],
            }
        )
    return rows


@login_required
@require_http_methods(["GET", "POST"])
def transfer_list_view(request: HttpRequest) -> HttpResponse:
    from apps.core.form_inputs import FormInputError, form_error_message, parse_form_date, parse_form_qty
    from apps.core.types import normalize_digits

    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    ip_addr = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="StockTransfer", ip_address=ip_addr)
    warehouses = active_warehouses(business, request.user)
    data = request.POST if request.method == "POST" else None
    default_from = warehouses[0].id if warehouses else ""
    default_to = warehouses[1].id if len(warehouses) > 1 else ""
    form_values = {
        "effective_date_jalali": (data or {}).get(
            "effective_date_jalali", format_jalali(today_tehran(), persian_digits=True)
        ),
        "from_wh": str((data or {}).get("from_wh", request.GET.get("from", default_from))),
        "to_wh": str((data or {}).get("to_wh", default_to)),
        "description": (data or {}).get("description", ""),
        "idempotency_key": (data or {}).get("idempotency_key", str(uuid.uuid4())),
    }
    rows = _goods_rows(business, warehouses, data)
    error_message = ""
    review = None

    if data is not None:
        require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="StockTransfer", ip_address=ip_addr)
        action = data.get("action", "review")
        try:
            by_id = {str(wh.id): wh for wh in warehouses}
            from_wh = by_id.get(form_values["from_wh"])
            to_wh = by_id.get(form_values["to_wh"])
            if from_wh is None or to_wh is None:
                raise FormInputError("انبار مبدأ و مقصد را انتخاب کنید.")
            if from_wh.pk == to_wh.pk:
                raise FormInputError("انبار مبدأ و مقصد نباید یکی باشند.")
            eff_date = parse_form_date(form_values["effective_date_jalali"], label="تاریخ انتقال")
            lines: list[TransferLineInput] = []
            chosen = []
            for row in rows:
                if not normalize_digits(row["qty"]).strip():
                    continue
                try:
                    qty = parse_form_qty(row["qty"], label="تعداد")
                except FormInputError as exc:
                    raise FormInputError(f"«{row['item'].name}»: " + form_error_message(exc)) from exc
                if qty <= 0:
                    continue
                lines.append(TransferLineInput(item=row["item"], qty_milli=qty))
                have = int(row["stock_json"].get(str(from_wh.id), 0))
                chosen.append({"item": row["item"], "qty": qty, "have": have, "short": have < qty})
            if not lines:
                raise FormInputError("دست‌کم برای یک کالا تعداد انتقال را بنویسید.")
            if action == "post":
                tr = post_stock_transfer(
                    business=business, from_warehouse=from_wh, to_warehouse=to_wh, effective_date=eff_date,
                    lines=lines, actor=request.user, description=form_values["description"],
                    idempotency_key=form_values["idempotency_key"], ip_address=ip_addr,
                )
                messages.success(request, f"انتقال شمارهٔ {to_persian_digits(tr.number)} ثبت شد.")
                return redirect("inventory:transfer_detail", transfer_id=tr.pk)
            review = {
                "from": from_wh,
                "to": to_wh,
                "date": eff_date,
                "lines": chosen,
                "blocked": any(c["short"] for c in chosen),
            }
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    from apps.core.listing import paginate_list

    transfers_qs = (
        StockTransfer.objects.filter(business=business)
        .select_related("from_warehouse", "to_warehouse")
        .order_by("-effective_date", "-id")
    )
    transfers, pagination = paginate_list(request, transfers_qs)
    return render(
        request,
        "inventory/transfers.html",
        {
            "business": business,
            "section": section("stock"),
            "warehouses": warehouses,
            "rows": rows,
            "form_values": form_values,
            "error_message": error_message,
            "review": review,
            "transfers": transfers,
            "pagination": pagination,
            "can_post": has_business_permission(request.user, business, PERM_POST_DOCUMENT),
        },
    )


@login_required
@require_GET
def transfer_detail_view(request: HttpRequest, transfer_id: int) -> HttpResponse:
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="StockTransfer",
                                resource_id=str(transfer_id), ip_address=extract_client_ip(request))
    tr = get_object_or_404(
        StockTransfer.objects.select_related("from_warehouse", "to_warehouse", "created_by"), pk=transfer_id,
        business=business,
    )
    lines = list(tr.lines.select_related("item"))
    return render(
        request,
        "inventory/transfer_detail.html",
        {
            "business": business,
            "section": section("stock"),
            "transfer": tr,
            "lines": lines,
            "show_value": has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST),
            "can_reverse": tr.status == StockTransfer.STATUS_POSTED
            and has_business_permission(request.user, business, PERM_REVERSE_DOCUMENT),
            "default_date": format_jalali(tr.effective_date, persian_digits=True),
        },
    )


@login_required
@require_POST
def transfer_reverse_view(request: HttpRequest, transfer_id: int) -> HttpResponse:
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    tr = get_object_or_404(StockTransfer, pk=transfer_id, business=business)
    try:
        raw = request.POST.get("effective_date_jalali") or format_jalali(tr.effective_date, persian_digits=False)
        reverse_stock_transfer(
            transfer=tr, effective_date=jalali_to_gregorian(raw), actor=request.user,
            reason=request.POST.get("reason", ""), ip_address=extract_client_ip(request),
        )
        messages.success(request, f"انتقال شمارهٔ {to_persian_digits(tr.number)} حذف شد و کالاها به انبار مبدأ برگشتند.")
    except (ValueError, ValidationError) as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    return redirect("inventory:transfer_detail", transfer_id=tr.pk)

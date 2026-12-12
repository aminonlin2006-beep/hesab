"""Minimal Persian production UI on existing templates (no redesign, phase 8)."""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.core.context_processors import get_request_business
from apps.core.form_inputs import parse_form_date, parse_form_qty
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import normalize_digits, today_tehran
from apps.inventory.models import Item, Warehouse
from apps.production.models import BillOfMaterials, BomLine, ProductionOrder
from apps.production.services import PERM_PRODUCTION, post_order, reverse_order, validate_bom


def _business(request: HttpRequest):
    business, _ = get_request_business(request)
    if business is not None:
        require_business_permission(
            request.user, business, PERM_PRODUCTION, resource_type="Production",
            ip_address=extract_client_ip(request),
        )
    return business


def _int(raw: str | None, label: str) -> int:
    text = normalize_digits((raw or "").strip()).replace(",", "").replace("٬", "")
    if not text:
        return 0
    try:
        value = int(text)
    except ValueError:
        raise ValidationError(f"{label} باید عدد صحیح باشد.")
    if value < 0:
        raise ValidationError(f"{label} نمی‌تواند منفی باشد.")
    return value


@login_required
def order_list_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    orders = ProductionOrder.objects.filter(business=business).select_related(
        "bom__product", "warehouse"
    )
    return render(request, "production/order_list.html", {"orders": orders})


@login_required
@require_http_methods(["GET", "POST"])
def order_create_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    boms = BillOfMaterials.objects.filter(business=business, is_active=True).select_related("product")
    warehouses = Warehouse.objects.filter(business=business, is_active=True)
    if request.method == "POST":
        try:
            bom = get_object_or_404(boms, pk=_int(request.POST.get("bom"), "فرمول ساخت"))
            warehouse = get_object_or_404(
                warehouses, pk=_int(request.POST.get("warehouse"), "انبار")
            )
            order = ProductionOrder.objects.create(
                business=business,
                bom=bom,
                warehouse=warehouse,
                effective_date=parse_form_date(
                    request.POST.get("effective_date"), label="تاریخ سند"
                ),
                planned_qty_milli=parse_form_qty(
                    request.POST.get("planned_qty") or "0", label="مقدار برنامه‌ای"
                ),
                produced_qty_milli=parse_form_qty(
                    request.POST.get("produced_qty"), label="مقدار تولید سالم"
                ),
                waste_qty_milli=parse_form_qty(
                    request.POST.get("waste_qty") or "0", label="ضایعات غیرعادی"
                ),
                labor_rial=_int(request.POST.get("labor_rial"), "دستمزد مستقیم"),
                overhead_rial=_int(request.POST.get("overhead_rial"), "سربار"),
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(request, "کارت تولید ساخته شد؛ برای ثبت قطعی وارد کارت شوید.")
            return redirect("production:order_detail", order_id=order.pk)
    return render(
        request, "production/order_form.html",
        {"boms": boms, "warehouses": warehouses},
    )


@login_required
@require_http_methods(["GET", "POST"])
def order_detail_view(request: HttpRequest, order_id: int) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    order = get_object_or_404(
        ProductionOrder.objects.select_related("bom__product", "warehouse"),
        pk=order_id, business=business,
    )
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "post":
                post_order(order=order, actor=request.user)
                messages.success(
                    request, "کارت تولید ثبت قطعی شد و سند حسابداری آن ساخته شد."
                )
            elif action == "reverse":
                reverse_order(
                    order=order, actor=request.user, effective_date=today_tehran(),
                    reason="برگشت کارت تولید",
                )
                messages.success(request, "کارت تولید برگشت خورد.")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect("production:order_detail", order_id=order.pk)
    return render(
        request, "production/order_detail.html",
        {
            "order": order,
            "bom_lines": order.bom.lines.select_related("material"),
            "consumptions": order.consumptions.select_related("material"),
        },
    )


@login_required
def bom_list_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    boms = BillOfMaterials.objects.filter(business=business).select_related("product")
    return render(request, "production/bom_list.html", {"boms": boms})


@login_required
@require_http_methods(["GET", "POST"])
def bom_create_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    items = Item.objects.filter(
        business=business, item_type=Item.TYPE_GOODS, is_active=True
    )
    if request.method == "POST":
        try:
            product = get_object_or_404(items, pk=_int(request.POST.get("product"), "محصول"))
            bom = BillOfMaterials(
                business=business,
                product=product,
                name=(request.POST.get("name") or "").strip(),
                output_qty_milli=parse_form_qty(
                    request.POST.get("output_qty") or "1", label="مقدار خروجی مبنا"
                ),
            )
            bom.save()
            materials = request.POST.getlist("material")
            quantities = request.POST.getlist("material_qty")
            wastes = request.POST.getlist("waste_percent")
            for material_id, qty_raw, waste_raw in zip(materials, quantities, wastes):
                if not material_id:
                    continue
                material = get_object_or_404(items, pk=_int(material_id, "مادهٔ اولیه"))
                BomLine.objects.create(
                    bom=bom,
                    material=material,
                    qty_milli=parse_form_qty(qty_raw, label="مقدار مصرف ماده"),
                    waste_percent=_int(waste_raw, "ضایعات استاندارد"),
                )
            validate_bom(bom)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect("production:bom_create")
        messages.success(request, "فرمول ساخت ثبت شد.")
        return redirect("production:bom_list")
    return render(
        request, "production/bom_form.html",
        {"items": items, "rows": range(5)},
    )

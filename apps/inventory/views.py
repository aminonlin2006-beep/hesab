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
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_CHANGE_NEGATIVE_POLICY,
    PERM_POST_STOCK_COUNT,
    PERM_VIEW_REPORTS,
)
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import format_jalali, parse_qty_milli, today_tehran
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
    next_item_code,
    post_stock_count,
    rebuild_stock_balance,
    update_item_negative_policy,
)
from apps.ledger.models import Account


def _create_item_with_opening(*, opening_qty_milli: int = 0, **kwargs):
    """Phase 3 (B-12): create an item and, when an opening quantity is given,
    post it through the existing P-18 opening-balance service in the same
    transaction (so a rejected opening leaves no half-created item).
    Opening stock is only possible before the business's opening batch is
    posted; afterwards the service rejects it with a clear message."""
    from django.db import transaction

    with transaction.atomic():
        item = create_item(**kwargs)
        if opening_qty_milli:
            if item.item_type != Item.TYPE_GOODS:
                raise ValidationError("موجودی اول دوره فقط برای کالا ثبت می‌شود، نه خدمت.")
            unit_cost = kwargs.get("default_purchase_price") or 0
            if unit_cost <= 0:
                raise ValidationError("برای موجودی اول دوره، قیمت خرید (بهای واحد) را هم وارد کنید.")
            # Local import: treasury sits above inventory in the app graph.
            from apps.ledger.models import FiscalYear
            from apps.treasury.models import OpeningBatchLine
            from apps.treasury.services import OpeningLineInput, post_opening_balance

            business = kwargs["business"]
            today = today_tehran()
            fy = FiscalYear.objects.filter(
                business=business, start_date__lte=today, end_date__gte=today,
                status=FiscalYear.STATUS_OPEN,
            ).first()
            amount = (opening_qty_milli * unit_cost + 500) // 1000
            post_opening_balance(
                business=business,
                effective_date=fy.start_date if fy else today,
                lines=[OpeningLineInput(
                    line_kind=OpeningBatchLine.KIND_INVENTORY,
                    direction=OpeningBatchLine.DIR_DEBIT,
                    amount_rial=amount,
                    item=item,
                    warehouse=ensure_default_warehouse(business),
                    qty_milli=opening_qty_milli,
                    description=f"موجودی اول دورهٔ {item.name}",
                )],
                actor=kwargs["actor"],
                description="موجودی اول دورهٔ کالا",
                ip_address=kwargs.get("ip_address"),
            )
        return item

@login_required
@require_http_methods(["GET", "POST"])
def item_list_view(request: HttpRequest) -> HttpResponse:
    from apps.core.form_inputs import form_error_message, parse_form_amount, parse_form_qty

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
                item.default_sale_price = parse_form_amount(
                    request.POST.get("default_sale_price"), business.display_currency, label="قیمت فروش"
                )
                item.default_purchase_price = parse_form_amount(
                    request.POST.get("default_purchase_price"), business.display_currency, label="قیمت خرید"
                )
                if "tax_label" in request.POST:
                    item.tax_label = request.POST.get("tax_label", Item.TAX_UNKNOWN)
                    if item.tax_label not in (Item.TAX_UNKNOWN, Item.TAX_EXEMPT, Item.TAX_TAXABLE):
                        raise ValidationError("برچسب مالیاتی نامعتبر است.")
                item.is_active = request.POST.get("is_active", "on") == "on"
                raw_reorder = (request.POST.get("reorder_point") or "").strip()
                item.reorder_point_milli = parse_form_qty(raw_reorder, label="نقطهٔ سفارش") if raw_reorder else 0
                item.save()
                messages.success(request, f"مشخصات «{item.name}» ویرایش شد.")
            else:
                sale_price = parse_form_amount(
                    request.POST.get("default_sale_price"), business.display_currency, label="قیمت فروش"
                )
                purchase_price = parse_form_amount(
                    request.POST.get("default_purchase_price"), business.display_currency, label="قیمت خرید"
                )
                opening_qty_raw = (request.POST.get("opening_qty") or "").strip()
                opening_qty_milli = parse_form_qty(opening_qty_raw, label="موجودی اول دوره") if opening_qty_raw else 0
                rev_code = (request.POST.get("revenue_account_code") or "").strip() or None
                unit_name = (request.POST.get("alt_unit_name") or "").strip()
                alt_factor_raw = (request.POST.get("alt_unit_factor") or "").strip()
                conversions = []
                if unit_name and alt_factor_raw:
                    conversions.append((unit_name, parse_qty_milli(alt_factor_raw)))

                item = _create_item_with_opening(
                    business=business,
                    item_type=request.POST.get("item_type", Item.TYPE_GOODS),
                    code=(request.POST.get("code") or "").strip() or next_item_code(business),
                    barcode=request.POST.get("barcode", ""),
                    name=request.POST.get("name", ""),
                    base_unit=request.POST.get("base_unit", "عدد"),
                    is_integer_only=request.POST.get("is_integer_only") == "on",
                    default_sale_price=sale_price,
                    default_purchase_price=purchase_price,
                    opening_qty_milli=opening_qty_milli,
                    revenue_account=rev_code,
                    negative_stock_policy=request.POST.get("negative_stock_policy", Item.NEG_INHERIT),
                    tax_label=request.POST.get("tax_label", Item.TAX_UNKNOWN),
                    unit_conversions=conversions,
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"«{item.name}» با کد {item.code} ثبت شد.")
            return redirect("inventory:item_list")
        except (ValueError, ValidationError) as exc:
            messages.error(request, form_error_message(exc))

    from django.db.models import F, Q
    from django.db.models.functions import Length
    from django.urls import reverse

    from apps.commerce.previews import amount_input_text
    from apps.core.listing import chips, fa_money, fa_number, parse_sort, persian_letters_expr, section
    from apps.core.services import has_business_permission
    from apps.core.types import format_qty_milli, normalize_digits, to_persian_digits

    # List-print fix: explicit sort. Default: name (Persian alphabetical);
    # the old code-length-then-code order stays as the "code" option.
    item_sorts = {
        "name": ("نام (الفبا)", (persian_letters_expr("name"), Length("code"), "code", "id")),
        "name_desc": ("نام (عکس الفبا)", (persian_letters_expr("name").desc(), Length("code"), "code", "-id")),
        "code": ("کد (صعودی)", (Length("code"), "code", "id")),
        "code_desc": ("کد (نزولی)", (Length("code").desc(), F("code").desc(), "-id")),
    }
    sort_key, (_sort_label, sort_order) = parse_sort(request, item_sorts, "name")
    items = (
        Item.objects.filter(business=business)
        .select_related("revenue_account")
        .prefetch_related("unit_conversions", "stock_balances")
        .order_by(*sort_order)
    )
    pick_kardex = request.GET.get("pick") == "kardex"
    kind = request.GET.get("kind", "")
    if pick_kardex:
        items = items.filter(item_type=Item.TYPE_GOODS)
    elif kind in (Item.TYPE_GOODS, Item.TYPE_SERVICE):
        items = items.filter(item_type=kind)
    else:
        kind = ""
    query = (request.GET.get("q") or "").strip()[:150]
    if query:
        from apps.core.listing import persian_search_expr
        from apps.core.types import normalize_search_text

        code = normalize_digits(query)
        items = items.annotate(_norm_name=persian_search_expr("name")).filter(
            Q(_norm_name__icontains=normalize_search_text(query)) | Q(code__icontains=code) | Q(barcode=code)
        )
    from apps.core.listing import paginate_list

    page_obj, pagination = paginate_list(request, items)
    items = list(page_obj.object_list)
    revenue_accounts = Account.objects.filter(
        business=business,
        is_postable=True,
        is_active=True,
    ).filter(code__regex=r"^4[12]").order_by("code")

    unit = business.display_currency
    can_edit = has_business_permission(request.user, business, PERM_ADD_ACCOUNT)
    can_policy = has_business_permission(request.user, business, PERM_CHANGE_NEGATIVE_POLICY)
    base = reverse("inventory:item_list")
    records = []
    for it in items:
        goods = it.item_type == Item.TYPE_GOODS
        stock = sum(b.qty_milli for b in it.stock_balances.all())
        stock_text = (
            to_persian_digits(format_qty_milli(stock)).translate({ord(","): "٬", ord("."): "٫"}) + " " + it.base_unit
            if goods
            else "خدمت"
        )
        kardex = reverse("inventory:item_kardex", args=[it.id]) if goods else ""
        links = []
        if goods and pick_kardex:
            # Phase 1 UI redesign (audit §2.2): the picker had no row action
            # at all — the row was clickable with no affordance. A visible
            # «مشاهده کاردکس» link per row (mobile cards render it too).
            links.append(("مشاهده کاردکس", kardex))
        if goods and not pick_kardex:
            links.append(("کاردکس", kardex))
        if (can_edit or can_policy) and not pick_kardex:
            links.append(("ویرایش", f"{base}?edit={it.id}"))
        price = fa_money(it.default_sale_price, unit) if it.default_sale_price else "—"
        records.append(
            {
                "title": it.name,
                "url": kardex if pick_kardex else "",
                "meta": f"کد {fa_number(it.code)} · " + ("موجودی: " + stock_text if goods else "خدمت"),
                "amount": ("قیمت فروش: " + price) if it.default_sale_price else "",
                "badge": None if it.is_active else ("reversed", "غیرفعال"),
                "cells": [it.name, fa_number(it.code), f"{it.get_item_type_display()} ({it.base_unit})", stock_text, price, it.get_tax_label_display()],
                "links": links,
            }
        )
    editing = None
    if (can_edit or can_policy) and request.GET.get("edit", "").isdigit():
        editing = Item.objects.filter(business=business, pk=int(request.GET["edit"])).prefetch_related("unit_conversions").first()

    return render(
        request,
        "inventory/items.html",
        {
            "business": business,
            "items": items,
            "pick_kardex": pick_kardex,
            "revenue_accounts": revenue_accounts,
            "records": records,
            "query": query,
            "editing": editing,
            "editing_price": amount_input_text(editing.default_sale_price, unit) if editing and editing.default_sale_price else "",
            "editing_purchase_price": amount_input_text(editing.default_purchase_price, unit) if editing and editing.default_purchase_price else "",
            "can_edit": can_edit,
            "can_policy": can_policy,
            "pagination": pagination,
            "form_open": request.method == "POST",
            "kind_chips": [] if pick_kardex else chips(base, "kind", [("", "همه"), (Item.TYPE_GOODS, "کالا"), (Item.TYPE_SERVICE, "خدمت")], kind, keep={"q": query, "sort": sort_key}),
            "filter_hidden": [("kind", kind), ("pick", "kardex" if pick_kardex else "")],
            "list_columns": ["نام", "کد", "نوع و واحد", "موجودی", "قیمت فروش", "برچسب مالیاتی"],
            "sort_options": [(key, label) for key, (label, _order) in item_sorts.items()],
            "sort_current": sort_key,
            "unit_label": "تومان" if unit == "toman" else "ریال",
            "section": section("stock"),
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

def _kardex_data(request, business, item):
    """Shared by the kardex page and its print view: warehouse selection,
    balance, movements and the rebuild check.

    Phase 5: optional date_from/date_to (Jalali, lenient — an invalid date
    is ignored, the page never errors). Safe to filter: each movement
    stores its own post_qty_milli/post_value_rial, so the shown rows keep
    their correct running balances.
    """
    from django.core.exceptions import PermissionDenied
    from django.urls import reverse

    from apps.core.member_limits import allowed_warehouse_ids
    from apps.core.types import jalali_to_gregorian
    from apps.inventory.models import Warehouse

    raw_from = (request.GET.get("date_from") or "").strip()
    raw_to = (request.GET.get("date_to") or "").strip()
    # Review 2: validate each date independently — an invalid date_to must
    # not discard a valid date_from (and vice versa); only the invalid one
    # is ignored. Both the displayed movements and the print view share
    # this helper, so the filters stay consistent between them.
    date_from = date_to = None
    if raw_from:
        try:
            date_from = jalali_to_gregorian(raw_from)
        except ValueError:
            pass
    if raw_to:
        try:
            date_to = jalali_to_gregorian(raw_to)
        except ValueError:
            pass
    wh = ensure_default_warehouse(business)
    # Batch 5-C3: one kardex per warehouse; chips appear when the item has moved in more than one.
    # Review 1 (Major 6): the member's warehouse restriction applies BEFORE
    # the report is built — a restricted member must never see, or be able
    # to request, another warehouse's kardex.
    allowed = allowed_warehouse_ids(request.user, business)
    used = list(
        Warehouse.objects.filter(business=business)
        .filter(pk__in=StockMovement.objects.filter(business=business, item=item).values("warehouse_id"))
        .order_by("-is_default", "name")
    )
    if allowed is not None:
        used = [w for w in used if w.id in allowed]
    raw_wh = request.GET.get("wh", "")
    if raw_wh.isdigit():
        requested = next((w for w in used if w.id == int(raw_wh)), None)
        if requested is not None:
            wh = requested
        elif allowed is not None:
            # Explicitly requested a warehouse outside the member's limit.
            target = Warehouse.objects.filter(business=business, pk=int(raw_wh)).first()
            if target is not None and target.id not in allowed:
                raise PermissionDenied("شما اجازهٔ مشاهدهٔ این انبار را ندارید.")
            # Otherwise (never moved here / does not exist): keep the
            # previous fallback to the default warehouse.
    elif used and wh not in used:
        wh = used[0]
    if allowed is not None and wh.id not in allowed:
        # The default warehouse is outside the member's limit (and the item
        # never moved in an allowed one): fall back to the first allowed
        # warehouse instead of showing a restricted one.
        first_allowed = (
            Warehouse.objects.filter(business=business, pk__in=allowed)
            .order_by("-is_default", "name")
            .first()
        )
        if first_allowed is not None:
            wh = first_allowed
    base = reverse("inventory:item_kardex", args=[item.id])
    # Review 2: switching warehouses must keep the selected date range
    # (it is cleared only through the remove-filter action, not by
    # navigating). The raw Jalali strings are kept as typed.
    from urllib.parse import urlencode

    chip_params = {}
    if raw_from:
        chip_params["date_from"] = raw_from
    if raw_to:
        chip_params["date_to"] = raw_to
    wh_chips = (
        [
            {"label": w.name, "url": f"{base}?{urlencode({'wh': w.id, **chip_params})}", "active": w.id == wh.id}
            for w in used
        ]
        if len(used) > 1
        else []
    )
    bal = StockBalance.objects.filter(business=business, item=item, warehouse=wh).first()
    movements = list(
        StockMovement.objects.filter(business=business, item=item, warehouse=wh).order_by(
            "effective_date", "id"
        )
    )
    if date_from:
        movements = [m for m in movements if m.effective_date >= date_from]
    if date_to:
        movements = [m for m in movements if m.effective_date <= date_to]
    rebuild_info = rebuild_stock_balance(business=business, item=item, warehouse=wh)
    return {
        "warehouse": wh,
        "wh_chips": wh_chips,
        "balance": bal,
        "movements": movements,
        "rebuild_info": rebuild_info,
        "date_from": raw_from,
        "date_to": raw_to,
    }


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
    data = _kardex_data(request, business, item)

    return render(
        request,
        "inventory/kardex.html",
        {
            "business": business,
            "item": item,
            "balance": data["balance"],
            "movements": data["movements"],
            "rebuild_info": data["rebuild_info"],
            "warehouse": data["warehouse"],
            "wh_chips": data["wh_chips"],
            "date_from": data["date_from"],
            "date_to": data["date_to"],
        },
    )


@login_required
@require_GET
def item_kardex_print_view(request: HttpRequest, item_id: int) -> HttpResponse:
    """Phase 2: standalone A4 print of one item's kardex."""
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
    data = _kardex_data(request, business, item)
    from django.urls import reverse

    back_url = reverse("inventory:item_kardex", args=[item.id])
    if data["warehouse"]:
        back_url += f"?wh={data['warehouse'].id}"
    if data["date_from"]:
        back_url += f"&date_from={data['date_from']}"
    if data["date_to"]:
        back_url += f"&date_to={data['date_to']}"
    return render(
        request,
        "inventory/kardex_print.html",
        {
            "business": business,
            "item": item,
            "balance": data["balance"],
            "movements": data["movements"],
            "warehouse": data["warehouse"],
            "doc_title": f"کاردکس {item.name}",
            "doc_subtitle": data["warehouse"].name if data["warehouse"] else "",
            # R3-9 (deferred CodeRabbit review-3 item, folded into this
            # phase's kardex print work): the filtered date range, as
            # typed (Jalali), so the printed kardex says which range it
            # covers. _kardex_data already validates each date
            # independently; an invalid one is ignored upstream.
            "date_from": data["date_from"],
            "date_to": data["date_to"],
            "page_size": "A4",
            "back_url": back_url,
        },
    )


def _stock_section() -> dict:
    from apps.core.navigation import NAV_SECTIONS

    return next(sec for sec in NAV_SECTIONS if sec["id"] == "stock")


@login_required
@require_http_methods(["GET", "POST"])
def stock_count_list_view(request: HttpRequest) -> HttpResponse:
    """Stock count form -> server review (system vs counted) -> post_stock_count (unchanged)."""
    from apps.core.form_inputs import FormInputError, form_error_message, parse_form_amount, parse_form_date, parse_form_qty
    from apps.core.types import normalize_digits
    from apps.inventory.services import compute_current_moving_avg_per_milli
    from apps.ledger.models import FiscalYear

    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="StockCount", ip_address=ip_addr
    )
    # Batch 5-C3: count one warehouse at a time (picked at the top of the page).
    from apps.inventory.transfers import active_warehouses, pick_warehouse

    count_whs = active_warehouses(business, request.user)
    try:
        wh = pick_warehouse(business, request.POST.get("wh") or request.GET.get("wh", ""), request.user)
    except ValidationError:
        wh = count_whs[0] if count_whs else ensure_default_warehouse(business)
    unit = business.display_currency
    section = _stock_section()

    goods_items = list(
        Item.objects.filter(business=business, item_type=Item.TYPE_GOODS, is_active=True).order_by("code")
    )
    balances = {b.item_id: b for b in StockBalance.objects.filter(business=business, warehouse=wh)}
    data = request.POST if request.method == "POST" else {}
    typed_qty = dict(zip(data.getlist("item_id"), data.getlist("counted_qty"))) if data else {}
    typed_val = dict(zip(data.getlist("item_id"), data.getlist("unit_valuation"))) if data else {}
    item_rows = []
    for it in goods_items:
        bal = balances.get(it.id)
        sys_qty = bal.qty_milli if bal else 0
        item_rows.append(
            {
                "item": it,
                "balance": bal,
                "system_qty_milli": sys_qty,
                "counted": typed_qty.get(str(it.id), "")[:40],
                "valuation": typed_val.get(str(it.id), "")[:40],
            }
        )
    form_values = {
        "effective_date_jalali": data.get("effective_date_jalali", format_jalali(today_tehran(), persian_digits=True)),
        "description": data.get("description", "شمارش دوره‌ای انبار"),
        "idempotency_key": data.get("idempotency_key", str(uuid.uuid4())),
        "wh": str(wh.id),
    }
    error_message = ""

    if request.method == "POST":
        require_business_permission(
            request.user, business, PERM_POST_STOCK_COUNT, resource_type="StockCount", ip_address=ip_addr
        )
        action = request.POST.get("action", "review")
        try:
            from apps.core.member_limits import check_warehouse_allowed

            check_warehouse_allowed(request.user, business, wh)  # batch 5-B: per-member warehouses
            eff_date = parse_form_date(form_values["effective_date_jalali"], label="تاریخ شمارش")
            line_inputs: list[StockCountLineInput] = []
            chosen = []
            for idx, row in enumerate(item_rows, start=1):
                if not normalize_digits(row["counted"]).strip():
                    continue
                label = f"«{row['item'].name}»: "
                try:
                    c_qty = parse_form_qty(row["counted"], label="موجودی شمارش‌شده")
                    u_val = parse_form_amount(row["valuation"], unit, label="ارزش واحد") or None
                except FormInputError as exc:
                    raise FormInputError(label + form_error_message(exc)) from exc
                line_inputs.append(
                    StockCountLineInput(item=row["item"].id, counted_qty_milli=c_qty, unit_valuation_rial=u_val)
                )
                chosen.append((row, c_qty, u_val))
            if not line_inputs:
                raise FormInputError("دست‌کم برای یک کالا موجودی شمارش‌شده وارد کنید.")

            if action == "post":
                sc = post_stock_count(
                    business=business,
                    effective_date=eff_date,
                    lines=line_inputs,
                    actor=request.user,
                    warehouse=wh,
                    description=form_values["description"] or "شمارش انبار",
                    idempotency_key=form_values["idempotency_key"],
                    ip_address=ip_addr,
                )
                messages.success(request, f"سند شمارش شماره {sc.number} قطعی شد.")
                return redirect("inventory:stock_count_detail", count_id=sc.pk)

            if action == "review":
                errors: list[str] = []
                fy = FiscalYear.objects.filter(
                    business=business, start_date__lte=eff_date, end_date__gte=eff_date
                ).first()
                if fy is None or fy.status != FiscalYear.STATUS_OPEN:
                    errors.append("سال مالی باز متناظر با تاریخ شمارش یافت نشد.")
                if business.lock_date is not None and eff_date <= business.lock_date:
                    errors.append("تاریخ شمارش در بازه قفل‌شده قرار دارد.")
                review_rows = []
                for row, c_qty, u_val in chosen:
                    it = row["item"]
                    sys_qty = row["system_qty_milli"]
                    diff = c_qty - sys_qty
                    if it.is_integer_only and c_qty % 1000 != 0:
                        errors.append(f"کالای «{it.name}» فقط تعداد صحیح می‌پذیرد.")
                    if sys_qty < 0:
                        errors.append(
                            f"موجودی سیستمی «{it.name}» منفی است. ابتدا فاکتور خرید جاافتاده را ثبت کنید، بعد شمارش."
                        )
                    elif diff > 0 and u_val is None:
                        bal = row["balance"]
                        has_cost = bal is not None and (
                            compute_current_moving_avg_per_milli(bal) > 0 or bal.last_purchase_unit_cost > 0
                        )
                        if not has_cost:
                            errors.append(f"برای اضافی کالای «{it.name}» ارزش واحد را وارد کنید.")
                    review_rows.append(
                        {"item": it, "system": sys_qty, "counted": c_qty, "diff": diff, "diff_abs": abs(diff), "valuation": u_val}
                    )
                return render(
                    request,
                    "inventory/count_review.html",
                    {
                        "business": business,
                        "section": section,
                        "form_values": form_values,
                        "item_rows": item_rows,
                        "review_rows": review_rows,
                        "errors": errors,
                        "effective_date": eff_date,
                        "unit": unit,
                        "warehouse": wh if len(count_whs) > 1 else None,
                    },
                )
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    from apps.core.listing import paginate_list

    counts_qs = (
        StockCount.objects.filter(business=business)
        .select_related("warehouse", "fiscal_year", "journal_entry")
        .order_by("-effective_date", "-id")
    )
    counts, pagination = paginate_list(request, counts_qs)
    return render(
        request,
        "inventory/counts.html",
        {
            "business": business,
            "section": section,
            "counts": counts,
            "pagination": pagination,
            "item_rows": item_rows,
            "form_values": form_values,
            "error_message": error_message,
            "unit_label": "تومان" if unit == "toman" else "ریال",
            "warehouse": wh,
            "wh_chips": [
                {"label": w.name, "url": f"?wh={w.id}", "active": w.id == wh.id} for w in count_whs
            ] if len(count_whs) > 1 else [],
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
        {"business": business, "stock_count": sc, "lines": lines, "section": _stock_section()},
    )

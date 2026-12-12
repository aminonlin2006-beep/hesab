"""Commerce views: Parties, Sales/Purchase Invoices, Preflight, Returns, Reverse, Print."""

from __future__ import annotations

import hashlib
import uuid
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.commerce.models import Invoice, InvoiceLine, Party
from apps.commerce.previews import invoice_party_balances, invoice_share_text
from apps.inventory.services import next_item_code
from apps.core.reminders import reminder_for
from apps.commerce.services import (
    InvoiceLineInput,
    create_draft_invoice,
    create_party,
    ensure_walkin_party,
    is_allowed_purchase_expense_account,
    post_invoice,
    preflight_invoice,
    resolve_line_unit,
    update_party,
)

_INVOICE_DETAIL_CONTEXT_HOOKS = []


def register_invoice_detail_context_hook(fn) -> None:
    """Allow treasury to inject return-credit allocation context without circular imports (Fix-08)."""
    if fn not in _INVOICE_DETAIL_CONTEXT_HOOKS:
        _INVOICE_DETAIL_CONTEXT_HOOKS.append(fn)
from apps.core.context_processors import get_request_business
from apps.core.idempotency import acquire_idempotency_slot, complete_idempotency_slot
from apps.core.member_limits import allowed_warehouse_ids
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_POST_DOCUMENT,
    PERM_REVERSE_DOCUMENT,
    PERM_VIEW_REPORTS,
)
from apps.core.services import extract_client_ip, has_business_permission, require_business_permission
from apps.core.form_inputs import (
    FormInputError,
    form_error_message,
    parse_form_amount,
    parse_form_date,
    parse_form_id,
    parse_form_qty,
    row_prefix,
)
from apps.core.types import (
    amount_in_words,
    format_qty_milli,
    multiply_qty_price_rial,
    to_persian_digits,
    format_jalali,
    jalali_to_gregorian,
    normalize_digits,
    parse_qty_milli,
    parse_rial,
    today_tehran,
)
from apps.inventory.models import Item
from apps.treasury.models import CashMovement, CashTransaction, FinancialAccount
from apps.core.member_limits import can_change_sale_price, filter_financial_accounts
from apps.treasury.services import post_cash_sale_invoice
from apps.ledger.models import Account
from apps.commerce.editing import (
    SHIP_FIELDS,
    copy_prefill,
    delete_invoice,
    shipping_rows,
    invoice_edit_block_reason,
    invoice_form_prefill,
    replace_invoice,
    shipping_from_values,
)


def _duplicate_phone_warning(business, phone: str, *, exclude_id: int | None = None) -> str:
    """Phase 3 (B-11): warn (never block) when another active party already
    has this phone — shared family/company numbers are legitimate."""
    digits = normalize_digits(phone or "")
    if not digits:
        return ""
    qs = Party.objects.filter(business=business, phone=digits, is_active=True, is_system=False)
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    other = qs.order_by("id").first()
    if other is None:
        return ""
    return f"توجه: شمارهٔ تلفن با شخص «{other.name}» یکی است؛ اگر اشتباه است اصلاح کنید."

@login_required
@require_http_methods(["GET", "POST"])
def party_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="Party", ip_address=ip_addr
    )
    ensure_walkin_party(business)

    if request.method == "POST":
        action = request.POST.get("action", "create")
        name = request.POST.get("name", "")
        phone = request.POST.get("phone", "")
        address = (request.POST.get("address") or "").strip()
        payment_terms = request.POST.get("payment_terms", "")
        group_name = request.POST.get("group_name", "")
        addresses = [address] if address else []

        try:
            if action == "edit":
                party = get_object_or_404(Party, pk=request.POST.get("party_id"), business=business)
                update_party(
                    party=party,
                    actor=request.user,
                    name=name,
                    phone=phone,
                    addresses=addresses,
                    payment_terms=payment_terms,
                    group_name=group_name,
                    is_active=request.POST.get("is_active", "on") == "on",
                    ip_address=ip_addr,
                )
                messages.success(request, f"شخص «{party.name}» ویرایش شد.")
                _warn = _duplicate_phone_warning(business, phone, exclude_id=party.pk)
                if _warn:
                    messages.warning(request, _warn)
            else:
                party = create_party(
                    business=business,
                    name=name,
                    actor=request.user,
                    phone=phone,
                    addresses=addresses,
                    payment_terms=payment_terms,
                    group_name=group_name,
                    ip_address=ip_addr,
                )
                messages.success(request, f"شخص «{party.name}» ثبت شد.")
                _warn = _duplicate_phone_warning(business, phone, exclude_id=party.pk)
                if _warn:
                    messages.warning(request, _warn)
            return redirect("commerce:party_list")
        except ValidationError as exc:
            messages.error(request, exc.message if hasattr(exc, "message") else str(exc))

    from apps.commerce.previews import balance_text, party_balances
    from apps.core.listing import chips, fa_number, paginate_list, parse_sort, persian_letters_expr, section

    # List-print fix: explicit sort. Default: name (Persian alphabetical).
    party_sorts = {
        "name": ("نام (الفبا)", ("-is_system", persian_letters_expr("name"), "id")),
        "name_desc": ("نام (عکس الفبا)", ("-is_system", persian_letters_expr("name").desc(), "-id")),
    }
    sort_key, (_sort_label, sort_order) = parse_sort(request, party_sorts, "name")
    parties = Party.objects.filter(business=business).order_by(*sort_order)
    # Section 12-3: one balance per person; filter by balance instead of a role.
    bal_filter = request.GET.get("balance", "")
    if bal_filter not in ("debtor", "creditor", "settled"):
        bal_filter = ""
    query = (request.GET.get("q") or "").strip()[:150]
    if query:
        from apps.core.listing import persian_search_expr
        from apps.core.types import normalize_search_text

        parties = parties.annotate(_norm_name=persian_search_expr("name")).filter(
            Q(_norm_name__icontains=normalize_search_text(query)) | Q(phone__icontains=normalize_digits(query))
        )
    parties = list(parties)
    balances = party_balances(business, [p.id for p in parties])
    if bal_filter == "debtor":
        parties = [p for p in parties if balances.get(p.id, 0) > 0]
    elif bal_filter == "creditor":
        parties = [p for p in parties if balances.get(p.id, 0) < 0]
    elif bal_filter == "settled":
        parties = [p for p in parties if balances.get(p.id, 0) == 0]
    page_obj, pagination = paginate_list(request, parties)
    parties = list(page_obj.object_list)
    unit = business.display_currency

    can_edit = has_business_permission(request.user, business, PERM_ADD_ACCOUNT)
    base = reverse("commerce:party_list")
    records = []
    for party in parties:
        bal = balance_text(balances.get(party.id, 0), unit)
        links = [("صورت‌حساب", reverse("reporting:parties") + f"?section=statement&party_id={party.id}")]
        if can_edit and not party.is_system:
            links.append(("ویرایش", f"{base}?edit={party.id}" + (f"&balance={bal_filter}" if bal_filter else "")))
        phone = fa_number(party.phone) if party.phone else ""
        _roles = " و ".join(
            label for flag, label in ((party.is_customer, "مشتری"), (party.is_vendor, "تأمین‌کننده")) if flag
        )
        meta = " · ".join(part for part in (_roles, phone) if part)
        records.append(
            {
                "title": party.name + (" (سیستمی)" if party.is_system else ""),
                "meta": meta,
                "amount": "مانده: " + bal,
                "badge": None if party.is_active else ("reversed", "غیرفعال"),
                "cells": [party.name, phone or "—", party.payment_terms or "—", bal],
                "links": links,
            }
        )
    editing = None
    if can_edit and request.GET.get("edit", "").isdigit():
        editing = Party.objects.filter(business=business, pk=int(request.GET["edit"]), is_system=False).first()
    return render(
        request,
        "commerce/parties.html",
        {
            "business": business,
            "parties": parties,
            "balance_filter": bal_filter,
            "records": records,
            "query": query,
            "editing": editing,
            "form_open": request.method == "POST",
            "balance_chips": chips(
                base,
                "balance",
                [("", "همه"), ("debtor", "بدهکاران"), ("creditor", "بستانکاران"), ("settled", "تسویه‌شده")],
                bal_filter,
                keep={"q": query, "sort": sort_key},
            ),
            "list_columns": ["نام", "تلفن", "شرایط پرداخت", "مانده"],
            "sort_options": [(key, label) for key, (label, _order) in party_sorts.items()],
            "sort_current": sort_key,
            "balance_hidden": [("balance", bal_filter)],
            "pagination": pagination,
            "section": section("people"),
        },
    )


@login_required
@require_GET
def invoice_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="Invoice",
        ip_address=extract_client_ip(request),
    )

    inv_type = (request.GET.get("type") or "").strip()
    invoices = Invoice.objects.filter(business=business).select_related(
        "party", "fiscal_year", "reference_invoice"
    )
    if inv_type in {
        Invoice.TYPE_SALES,
        Invoice.TYPE_PURCHASE,
        Invoice.TYPE_SALES_RETURN,
        Invoice.TYPE_PURCHASE_RETURN,
    }:
        invoices = invoices.filter(invoice_type=inv_type)
    pick_return = request.GET.get("pick") == "return" and inv_type in {Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE}
    if pick_return:
        require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="Invoice")
        invoices = invoices.filter(status=Invoice.STATUS_POSTED)
    query = request.GET.get("q", "").strip()[:150]
    show_deleted = request.GET.get("show") == "deleted" and not pick_return
    status_filter = (request.GET.get("status") or "").strip()
    show_drafts = status_filter == Invoice.STATUS_DRAFT and not pick_return and not show_deleted
    if show_deleted:
        invoices = invoices.filter(status=Invoice.STATUS_REVERSED)
    elif show_drafts:
        invoices = invoices.filter(status=Invoice.STATUS_DRAFT)
    else:
        invoices = invoices.exclude(status=Invoice.STATUS_REVERSED)
    if query:
        normalized = normalize_digits(query)
        matches = Q(party__name__icontains=query) | Q(party__phone__icontains=normalized)
        if normalized.isascii() and normalized.isdecimal() and len(normalized) <= 18:
            matches |= Q(number=int(normalized))
        invoices = invoices.filter(matches)

    from django.db.models import F

    from apps.core.listing import (
        chips,
        fa_date,
        fa_money,
        fa_number,
        paginate_list,
        parse_sort,
        persian_letters_expr,
        section,
        status_badge,
    )

    # List-print fix: person-first rows + explicit sort. Default: newest first.
    invoice_sorts = {
        "date_desc": ("جدیدترین اول", ("-effective_date", F("number").desc(nulls_last=True), "-id")),
        "date_asc": ("قدیمی‌ترین اول", ("effective_date", F("number").asc(nulls_last=True), "id")),
        "name": ("نام شخص (الفبا)", (persian_letters_expr("party__name"), F("number").asc(nulls_last=True), "id")),
        "name_desc": ("نام شخص (عکس الفبا)", (persian_letters_expr("party__name").desc(), F("number").desc(nulls_last=True), "-id")),
        "number": ("شمارهٔ سند (صعودی)", (F("number").asc(nulls_last=True), "id")),
        "number_desc": ("شمارهٔ سند (نزولی)", (F("number").desc(nulls_last=True), "-id")),
        "amount_desc": ("مبلغ (بیشترین اول)", ("-net_total_rial", F("number").desc(nulls_last=True), "-id")),
        "amount_asc": ("مبلغ (کمترین اول)", ("net_total_rial", F("number").asc(nulls_last=True), "id")),
    }
    sort_key, (_sort_label, sort_order) = parse_sort(request, invoice_sorts, "date_desc")
    page_obj, pagination = paginate_list(request, invoices.order_by(*sort_order))
    invoices = list(page_obj.object_list)

    unit = business.display_currency
    records = []
    for inv in invoices:
        number_text = fa_number(inv.number) if inv.number else "پیش‌فاکتور"
        url = (
            reverse("commerce:invoice_return", args=[inv.id])
            if pick_return
            else reverse("commerce:invoice_detail", args=[inv.id])
        )
        records.append(
            {
                # List-print fix: the person is the row identity; the
                # document type + number is the muted second line.
                "title": inv.party.name,
                "url": url,
                "meta": f"{inv.get_invoice_type_display()} {number_text}",
                "date": fa_date(inv.effective_date),
                "amount": fa_money(inv.net_total_rial, unit),
                "badge": status_badge(inv.status, "پیش‌فاکتور" if inv.status == Invoice.STATUS_DRAFT else inv.get_status_display()),
                "cells": [inv.party.name, number_text, inv.get_invoice_type_display(), fa_date(inv.effective_date), fa_money(inv.net_total_rial, unit)],
                "links": [("چاپ", reverse("commerce:invoice_print", args=[inv.id]))],
            }
        )
    base = reverse("commerce:invoice_list")
    type_chips = [] if pick_return else chips(
        base,
        "type",
        [("", "همه"), (Invoice.TYPE_SALES, "فروش"), (Invoice.TYPE_PURCHASE, "خرید"),
         (Invoice.TYPE_SALES_RETURN, "برگشت از فروش"), (Invoice.TYPE_PURCHASE_RETURN, "برگشت از خرید")],
        inv_type,
        keep={"q": query, "sort": sort_key},
    )
    if type_chips:
        if show_deleted or show_drafts:
            for chip in type_chips:
                chip["active"] = False
        draft_query = {k: v for k, v in (("type", inv_type), ("q", query), ("sort", sort_key), ("status", Invoice.STATUS_DRAFT)) if v}
        type_chips.append({"label": "پیش‌فاکتورها", "url": base + "?" + urlencode(draft_query), "active": show_drafts})
        deleted_query = {k: v for k, v in (("type", inv_type), ("q", query), ("sort", sort_key), ("show", "deleted")) if v}
        type_chips.append({"label": "حذف‌شده‌ها", "url": base + "?" + urlencode(deleted_query), "active": show_deleted})
    is_purchase = inv_type in (Invoice.TYPE_PURCHASE, Invoice.TYPE_PURCHASE_RETURN)
    return render(
        request,
        "commerce/invoice_list.html",
        {
            "business": business,
            "invoices": invoices,
            "inv_type": inv_type,
            "pick_return": pick_return,
            "query": query,
            "records": records,
            "type_chips": type_chips,
            "section": section("purchase" if is_purchase else "sales"),
            "filter_hidden": [
                ("type", inv_type),
                ("status", Invoice.STATUS_DRAFT if show_drafts else ""),
                ("show", "deleted" if show_deleted else ""),
                ("pick", "return" if pick_return else ""),
            ],
            "pagination": pagination,
            "list_columns": ["شخص", "شماره", "نوع", "تاریخ", "مبلغ"],
            "sort_options": [(key, label) for key, (label, _order) in invoice_sorts.items()],
            "sort_current": sort_key,
            "empty_subtitle": "فاکتور حذف‌شده‌ای نیست." if show_deleted else ("پیش‌فاکتوری ثبت نشده است." if show_drafts else ("عبارت جست‌وجو را تغییر دهید." if query else ("فقط فاکتورهای قطعی قابل برگشت‌اند." if pick_return else "هنوز فاکتوری ثبت نشده است."))),
        },
    )


_EMPTY_INVOICE_ROW = {"item": "", "expense": "", "unit": "", "qty": "1", "price": "", "discount": "", "description": ""}
_INVOICE_ROW_FIELDS = (
    ("item", "line_item"),
    ("expense", "line_expense_account"),
    ("unit", "line_unit"),
    ("qty", "line_qty"),
    ("price", "line_price"),
    ("discount", "line_discount"),
    ("description", "line_description"),
)


def _invoice_rows_from_post(post) -> list[dict[str, str]]:
    """Raw row values exactly as typed, so they can be shown again after an error (Fix-22)."""
    columns = {key: post.getlist(field) for key, field in _INVOICE_ROW_FIELDS}
    count = max((len(values) for values in columns.values()), default=0)
    return [
        {key: (columns[key][i] if i < len(columns[key]) else "")[:200] for key, _ in _INVOICE_ROW_FIELDS}
        for i in range(count)
    ]


def _invoice_line_inputs(rows: list[dict[str, str]], unit: str) -> list[InvoiceLineInput]:
    lines: list[InvoiceLineInput] = []
    for idx, row in enumerate(rows, start=1):
        has_ref = bool(row["item"] or row["expense"])
        has_amount = any(normalize_digits(row[k]).strip("0., ") for k in ("price", "discount"))
        if not has_ref:
            if has_amount or row["description"].strip():
                raise FormInputError(f"{row_prefix(idx)}کالا، خدمت یا حساب هزینه را انتخاب کنید.")
            continue
        lines.append(
            InvoiceLineInput(
                item=parse_form_id(row["item"], missing_message=f"{row_prefix(idx)}کالا نامعتبر است.") if row["item"] else None,
                expense_account=row["expense"] or None,
                qty_milli=parse_form_qty(row["qty"], row=idx),
                unit_price_rial=parse_form_amount(row["price"], unit, label="قیمت واحد", row=idx),
                line_discount_rial=parse_form_amount(row["discount"], unit, label="تخفیف ردیف", row=idx),
                unit_name=row.get("unit", "").strip() if row["item"] else "",
                description=row["description"].strip(),
            )
        )
    return lines


SALE_CREDIT, SALE_CASH, SALE_POS = "credit", "cash", "pos"
SALE_MODES = (SALE_CREDIT, SALE_CASH, SALE_POS)


def _sale_financial_account(business, sale_mode: str, raw_id: str):
    """Cash box for «نقدی», bank account for «کارت‌خوان»; None for «نسیه»."""
    if sale_mode == SALE_CREDIT:
        return None
    wanted = FinancialAccount.TYPE_CASH if sale_mode == SALE_CASH else FinancialAccount.TYPE_BANK
    missing = "صندوق را انتخاب کنید." if sale_mode == SALE_CASH else "حساب بانکی کارت‌خوان را انتخاب کنید."
    fa_id = parse_form_id(raw_id, missing_message=missing)
    account = FinancialAccount.objects.filter(business=business, pk=fa_id, is_active=True).first()
    if account is None or account.account_type != wanted:
        raise FormInputError(missing)
    return account


def _invoice_section(invoice_type: str) -> dict[str, str]:
    """Colours of the menu section the invoice belongs to (sales / purchase)."""
    from apps.core.navigation import NAV_SECTIONS

    wanted = "purchase" if invoice_type in (Invoice.TYPE_PURCHASE, Invoice.TYPE_PURCHASE_RETURN) else "sales"
    return next(sec for sec in NAV_SECTIONS if sec["id"] == wanted)


_FA_SEPARATORS = str.maketrans({",": "٬", ".": "٫"})


def _item_meta(business, items) -> dict[str, dict[str, str]]:
    """Per item: code, base unit, units and current stock text for the line cards (display only)."""
    from apps.commerce.previews import item_units
    from apps.inventory.models import StockBalance

    stock: dict[int, int] = {}
    for bal in StockBalance.objects.filter(business=business, item__in=items):
        stock[bal.item_id] = stock.get(bal.item_id, 0) + bal.qty_milli
    meta: dict[str, dict[str, str]] = {}
    for it in items:
        is_goods = it.item_type == Item.TYPE_GOODS
        meta[str(it.id)] = {
            "name": it.name,
            "code": to_persian_digits(it.code),
            "unit": it.base_unit,
            "stock": (
                format_qty_milli(stock.get(it.id, 0), persian_digits=True).translate(_FA_SEPARATORS) + " " + it.base_unit
            )
            if is_goods
            else "خدمت",
            "units": item_units(it),
        }
    return meta


def _render_invoice_review(
    request,
    *,
    business,
    form_values,
    rows,
    unit,
    inv_type,
    eff_date,
    party_id,
    line_inputs,
    inv_disc,
    direct_cost,
    fin_account=None,
    warehouse=None,
    template="commerce/invoice_review.html",
    extra=None,
) -> HttpResponse:
    """«بازبینی پیش از ثبت»: server preflight + per-line amounts; the form values travel as hidden fields."""
    from apps.inventory.models import StockBalance

    party = Party.objects.filter(business=business, pk=party_id).first()
    preflight = preflight_invoice(
        business=business,
        invoice_type=inv_type,
        effective_date=eff_date,
        party=party_id,
        lines=line_inputs,
        invoice_discount_rial=inv_disc,
        direct_cost_rial=direct_cost,
        warehouse=warehouse,
    )
    item_ids = [ln.item for ln in line_inputs if ln.item]
    items = {it.id: it for it in Item.objects.filter(business=business, pk__in=item_ids)}
    accounts = {
        acc.code: acc
        for acc in Account.objects.filter(business=business, code__in=[ln.expense_account for ln in line_inputs if ln.expense_account])
    }
    stock: dict[int, int] = {}
    stock_qs = StockBalance.objects.filter(business=business, item_id__in=item_ids)
    if warehouse is not None:
        stock_qs = stock_qs.filter(warehouse=warehouse)  # batch 5-C3: the invoice's own warehouse
    for bal in stock_qs:
        stock[bal.item_id] = stock.get(bal.item_id, 0) + bal.qty_milli

    sign = -1 if inv_type == Invoice.TYPE_SALES else 1
    review_lines = []
    moved: dict[int, int] = {}
    for ln in line_inputs:
        gross = multiply_qty_price_rial(ln.qty_milli, ln.unit_price_rial)
        item = items.get(ln.item) if ln.item else None
        try:
            unit_name, _factor, base_qty = resolve_line_unit(item, ln.unit_name, ln.qty_milli)
        except ValidationError:
            unit_name, base_qty = ln.unit_name, ln.qty_milli  # preflight lists the error
        if item is not None and item.item_type == Item.TYPE_GOODS:
            moved[item.id] = moved.get(item.id, 0) + base_qty
        review_lines.append(
            {
                "name": item.name if item else (accounts[ln.expense_account].name if ln.expense_account in accounts else ln.expense_account),
                "unit": unit_name if item else "",
                "qty_milli": ln.qty_milli,
                "unit_price_rial": ln.unit_price_rial,
                "line_discount_rial": ln.line_discount_rial,
                "net_rial": gross - ln.line_discount_rial,
            }
        )
    stock_effects = [
        {
            "name": items[item_id].name,
            "unit": items[item_id].base_unit,
            "before": stock.get(item_id, 0),
            "after": stock.get(item_id, 0) + sign * qty,
            "negative": stock.get(item_id, 0) + sign * qty < 0,
        }
        for item_id, qty in moved.items()
    ]
    summary = preflight.get("summary") or {}
    net_total = summary.get("net_total_rial")
    cash_effect = None
    if fin_account is not None:
        from apps.treasury.services import get_financial_account_balance

        in_transit = (
            form_values["sale_mode"] == SALE_POS
            and business.pos_settlement_account_code == business.POS_IN_TRANSIT
        )
        bucket = CashMovement.BUCKET_IN_TRANSIT if in_transit else CashMovement.BUCKET_SETTLED
        before = get_financial_account_balance(fin_account, bucket=bucket)
        cash_effect = {
            "account": fin_account,
            "in_transit": in_transit,
            "before": before,
            "after": before + (net_total or 0),
        }
    # UI redesign phase 2: the same builder also renders the print
    # preview (template=invoice_preview_print.html) — the filled form
    # as a pre-invoice document, without saving anything. `extra`
    # carries only print metadata (page_size, doc_title, doc_date).
    ctx = {
            "business": business,
            "form_values": form_values,
            "rows": rows,
            "unit": unit,
            "unit_label": "تومان" if unit == "toman" else "ریال",
            "section": _invoice_section(inv_type),
            "is_sales": inv_type == Invoice.TYPE_SALES,
            "party": party,
            "effective_date": eff_date,
            "review_lines": review_lines,
            "stock_effects": stock_effects,
            "preflight": preflight,
            "subtotal_rial": sum(rl["net_rial"] for rl in review_lines),
            "net_total_rial": net_total,
            "net_total_words": amount_in_words(net_total, unit) if net_total is not None else "",
            "sale_mode": form_values["sale_mode"],
            "cash_effect": cash_effect,
            "review_warehouse": warehouse if warehouse is not None and _many_warehouses(business) else None,
            "review_title": {SALE_CASH: "بازبینی فروش نقدی", SALE_POS: "بازبینی فروش با کارت‌خوان"}.get(
                form_values["sale_mode"], "بازبینی فاکتور فروش"
            ),
        }
    if extra:
        ctx.update(extra)
    return render(
        request,
        template,
        ctx,
    )


def _form_warehouses(business, user) -> list:
    """Batch 5-C3: the warehouse picker on the invoice form (shown only with more than one)."""
    from apps.inventory.transfers import active_warehouses

    whs = active_warehouses(business, user)
    return whs if len(whs) > 1 else []


def _many_warehouses(business) -> bool:
    from apps.inventory.models import Warehouse

    return Warehouse.objects.filter(business=business, is_active=True).count() > 1


def _save_form_reminder(request: HttpRequest, business, inv) -> None:
    """Batch 5: «قرار تسویه» typed in the invoice form becomes a reminder (optional)."""
    raw = (request.POST.get("remind_date") or "").strip()
    if not raw or inv is None or inv.status != Invoice.STATUS_POSTED:
        return
    from apps.core.reminders import set_reminder

    try:
        days = request.POST.get("remind_days") or "2"
        set_reminder(
            business=business, doc_type="invoice", doc_id=inv.id, due_date=parse_form_date(raw, label="تاریخ تسویه"),
            days_before=int(normalize_digits(days)) if normalize_digits(days).isdigit() else 2,
            note=(request.POST.get("remind_note") or "")[:200], is_active=True, actor=request.user,
        )
    except (ValueError, ValidationError):
        messages.warning(request, "فاکتور ثبت شد، ولی تاریخ یادآوری نامعتبر بود؛ از صفحهٔ فاکتور دوباره بزنید.")


def _after_post(inv, then_print: bool) -> HttpResponse:
    """After «ثبت»: the invoice page; after «ثبت و چاپ»: the print page."""
    if then_print:
        return redirect("commerce:invoice_print", invoice_id=inv.pk)
    return redirect("commerce:invoice_detail", invoice_id=inv.pk)


@login_required
@require_http_methods(["GET", "POST"])
def invoice_create_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_POST_DOCUMENT, resource_type="Invoice", ip_address=ip_addr
    )
    ensure_walkin_party(business)

    default_type = request.GET.get("type", Invoice.TYPE_SALES)
    if default_type not in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE):
        default_type = Invoice.TYPE_SALES

    error_message = ""
    unit = business.display_currency
    default_date = format_jalali(today_tehran(), persian_digits=True)
    form_values = {
        "invoice_type": request.POST.get("invoice_type", default_type),
        "effective_date_jalali": request.POST.get("effective_date_jalali", default_date),
        "party_id": request.POST.get("party_id", ""),
        "invoice_discount": request.POST.get("invoice_discount", ""),
        "direct_cost": request.POST.get("direct_cost", ""),
        "description": request.POST.get("description", ""),
        "idempotency_key": request.POST.get("idempotency_key", str(uuid.uuid4())),
        "sale_mode": request.POST.get("sale_mode", request.GET.get("mode", SALE_CREDIT)),
        "financial_account_id": request.POST.get("financial_account_id", ""),
        "replaces_id": request.POST.get("replaces_id", ""),
        "remind_date": request.POST.get("remind_date", ""),
        "remind_days": request.POST.get("remind_days", "2"),
        "remind_note": request.POST.get("remind_note", ""),
        "warehouse_id": request.POST.get("warehouse_id", request.GET.get("wh", "")),
    }
    for key, _label, _kind in SHIP_FIELDS:
        form_values[f"ship_{key}"] = request.POST.get(f"ship_{key}", "")
    rows = _invoice_rows_from_post(request.POST) if request.method == "POST" else []

    # Section 12-B: «ویرایش» opens this form filled with the invoice; saving replaces it.
    original = None
    edit_id = request.POST.get("replaces_id") or (request.GET.get("edit", "") if request.method == "GET" else "")
    if str(edit_id).isdigit():
        original = Invoice.objects.filter(business=business, pk=int(edit_id)).first()
        if original is None:
            return redirect("commerce:invoice_list")
        block = invoice_edit_block_reason(original)
        if block and request.method == "GET":
            messages.error(request, block)
            return redirect("commerce:invoice_detail", invoice_id=original.pk)
        if request.method == "GET":
            prefill, rows = invoice_form_prefill(original, business.display_currency)
            form_values.update(prefill)
        form_values["replaces_id"] = str(original.pk)
        default_type = original.invoice_type
    # Batch 3: «کپی فاکتور» and «بازگردانی» (of a deleted invoice) open the form filled; saving makes a new one.
    copy_id = request.GET.get("copy", "") if request.method == "GET" and original is None else ""
    if str(copy_id).isdigit():
        source = Invoice.objects.filter(
            business=business, pk=int(copy_id), invoice_type__in=(Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE)
        ).first()
        if source is not None:
            prefill, rows = copy_prefill(source, business.display_currency)
            form_values.update(prefill)
            form_values["effective_date_jalali"] = default_date if source.status == Invoice.STATUS_POSTED else prefill["effective_date_jalali"]
            default_type = source.invoice_type
    if not rows:
        rows = [_EMPTY_INVOICE_ROW.copy()]

    if form_values["invoice_type"] not in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE):
        form_values["invoice_type"] = default_type
    if original is not None:
        form_values["invoice_type"] = original.invoice_type
    if (
        form_values["invoice_type"] != Invoice.TYPE_SALES
        or form_values["sale_mode"] not in SALE_MODES
        or original is not None  # an edit keeps the old receipt; no second cash receipt
    ):
        form_values["sale_mode"] = SALE_CREDIT
    sale_mode = form_values["sale_mode"]
    shipping = shipping_from_values(form_values)

    if request.method == "POST":
        action = request.POST.get("action", "draft")
        then_print = action == "post_print"  # «ثبت و چاپ»
        if then_print:
            action = "post"
        try:
            eff_date = parse_form_date(form_values["effective_date_jalali"])
            inv_type = form_values["invoice_type"]
            party_id = parse_form_id(form_values["party_id"], missing_message="شخص را انتخاب کنید.")
            inv_disc = parse_form_amount(form_values["invoice_discount"], unit, label="تخفیف کل فاکتور")
            direct_cost = parse_form_amount(form_values["direct_cost"], unit, label="هزینهٔ مستقیم خرید")
            line_inputs = _invoice_line_inputs(rows, unit)
            # Batch 5-B: a member without «تغییر قیمت فروش» keeps each item's sale price.
            from apps.core.member_limits import check_sale_prices

            check_sale_prices(request.user, business, inv_type, line_inputs)
            # Batch 5-C3: the warehouse picked on the form (or the default); members only use their own.
            from apps.inventory.transfers import pick_warehouse

            chosen_wh = pick_warehouse(business, form_values["warehouse_id"], request.user if any(ln.item for ln in line_inputs) else None)
            fin_account = _sale_financial_account(business, sale_mode, form_values["financial_account_id"])

            if action == "edit":
                pass  # back from the review page: show the form again with the same values
            elif action == "post" and original is not None:
                done = Invoice.objects.filter(
                    business=business, idempotency_key=form_values["idempotency_key"], status=Invoice.STATUS_POSTED
                ).first()
                if done is not None:  # the same form sent twice
                    return redirect("commerce:invoice_detail", invoice_id=done.pk)
                confirm = request.POST.get("confirm_warnings") in ("true", "on", "1")

                def post_new():
                    return post_invoice(
                        business=business,
                        invoice_type=inv_type,
                        effective_date=eff_date,
                        party=party_id,
                        lines=line_inputs,
                        actor=request.user,
                        invoice_discount_rial=inv_disc,
                        direct_cost_rial=direct_cost,
                        description=form_values["description"],
                        idempotency_key=form_values["idempotency_key"],
                        confirm_warnings=confirm,
                        ip_address=ip_addr,
                        shipping=shipping,
                        replaces=original,
                        warehouse=chosen_wh,
                    )

                inv = replace_invoice(original=original, post_new=post_new, actor=request.user, ip_address=ip_addr)
                messages.success(
                    request, f"فاکتور شماره {to_persian_digits(inv.number)} ثبت شد و جای فاکتور شماره {to_persian_digits(original.number)} را گرفت."
                )
                _save_form_reminder(request, business, inv)
                return _after_post(inv, then_print)
            elif action == "draft":
                if original is not None:
                    raise FormInputError("برای ویرایش فاکتور، «بازبینی» و سپس ثبت قطعی را بزنید.")
                if sale_mode != SALE_CREDIT:
                    raise FormInputError(
                        "پیش‌نویس فقط برای فروش نسیه ذخیره می‌شود؛ فروش نقدی و کارت‌خوان پس از بازبینی مستقیم ثبت می‌شوند."
                    )
                inv = create_draft_invoice(
                    business=business,
                    invoice_type=inv_type,
                    effective_date=eff_date,
                    party=party_id,
                    lines=line_inputs,
                    actor=request.user,
                    invoice_discount_rial=inv_disc,
                    direct_cost_rial=direct_cost,
                    description=form_values["description"],
                    shipping=shipping,
                    ip_address=ip_addr,
                    warehouse=chosen_wh,
                )
                messages.success(request, "پیش‌فاکتور ذخیره شد. از صفحهٔ آن چاپ یا ارسال کنید و هر وقت قطعی شد، «ثبت قطعی» را بزنید.")
                return redirect("commerce:invoice_detail", invoice_id=inv.pk)
            elif action == "post" and fin_account is not None:
                inv, receipt, _ = post_cash_sale_invoice(
                    business=business,
                    effective_date=eff_date,
                    party=party_id,
                    lines=line_inputs,
                    financial_account=fin_account,
                    method=CashTransaction.METHOD_POS if sale_mode == SALE_POS else CashTransaction.METHOD_CASH,
                    invoice_discount_rial=inv_disc,
                    description=form_values["description"],
                    idempotency_key=form_values["idempotency_key"],
                    confirm_warnings=request.POST.get("confirm_warnings") in ("true", "on", "1"),
                    actor=request.user,
                    ip_address=ip_addr,
                    shipping=shipping,
                    warehouse=chosen_wh,
                )
                messages.success(request, f"فاکتور شماره {to_persian_digits(inv.number)} و دریافت شماره {to_persian_digits(receipt.number)} ثبت قطعی شد.")
                return _after_post(inv, then_print)
            elif action == "post":
                inv = post_invoice(
                    business=business,
                    invoice_type=inv_type,
                    effective_date=eff_date,
                    party=party_id,
                    lines=line_inputs,
                    actor=request.user,
                    invoice_discount_rial=inv_disc,
                    direct_cost_rial=direct_cost,
                    description=form_values["description"],
                    idempotency_key=form_values["idempotency_key"],
                    confirm_warnings=request.POST.get("confirm_warnings") in ("true", "on", "1"),
                    ip_address=ip_addr,
                    shipping=shipping,
                    warehouse=chosen_wh,
                )
                messages.success(request, f"فاکتور شماره {to_persian_digits(inv.number)} ثبت قطعی شد.")
                _save_form_reminder(request, business, inv)
                return _after_post(inv, then_print)
            elif action == "preview_print":
                # UI redesign phase 2 (§4.2): «چاپ پیش‌نمایش» on the form —
                # the filled form as a pre-invoice document (A4), before
                # anything is saved. Same validation and preflight as the
                # review step; an invalid/empty form re-renders with an
                # error instead of printing anything (never a blank form).
                if not line_inputs:
                    raise FormInputError("دست‌کم یک ردیف کالا یا خدمت وارد کنید.")
                type_label = Invoice(invoice_type=inv_type).get_invoice_type_display()
                return _render_invoice_review(
                    request,
                    business=business,
                    form_values=form_values,
                    rows=rows,
                    unit=unit,
                    inv_type=inv_type,
                    eff_date=eff_date,
                    party_id=party_id,
                    line_inputs=line_inputs,
                    inv_disc=inv_disc,
                    direct_cost=direct_cost,
                    fin_account=fin_account,
                    warehouse=chosen_wh,
                    template="commerce/invoice_preview_print.html",
                    extra={
                        "page_size": "A4",
                        "doc_title": f"پیش‌فاکتور {type_label}",
                        "doc_date": eff_date,
                    },
                )
            else:  # "review": read-only preflight, nothing is saved
                if not line_inputs:
                    raise FormInputError("دست‌کم یک ردیف کالا یا خدمت وارد کنید.")
                return _render_invoice_review(
                    request,
                    business=business,
                    form_values=form_values,
                    rows=rows,
                    unit=unit,
                    inv_type=inv_type,
                    eff_date=eff_date,
                    party_id=party_id,
                    line_inputs=line_inputs,
                    inv_disc=inv_disc,
                    direct_cost=direct_cost,
                    fin_account=fin_account,
                    warehouse=chosen_wh,
                )
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    parties = Party.objects.filter(business=business, is_active=True).order_by("-is_system", "name")
    if form_values["invoice_type"] == Invoice.TYPE_PURCHASE:
        parties = parties.filter(is_system=False)
    items = Item.objects.filter(business=business, is_active=True).order_by("code")
    expense_accounts = [
        acc
        for acc in Account.objects.filter(
            business=business, is_postable=True, is_active=True
        ).order_by("code")
        if is_allowed_purchase_expense_account(acc)
    ]

    return render(
        request,
        "commerce/invoice_form.html",
        {
            "business": business,
            "form_values": form_values,
            "error_message": error_message,
            "parties": parties,
            "items": items,
            "expense_accounts": expense_accounts,
            "rows": rows,
            "unit": unit,
            "unit_label": "تومان" if unit == "toman" else "ریال",
            "section": _invoice_section(form_values["invoice_type"]),
            "item_meta": _item_meta(
                business, items.filter(pk__in=[int(r["item"]) for r in rows if str(r["item"]).isdigit()])
            ),
            "selected_party": parties.filter(pk=int(form_values["party_id"])).first()
            if str(form_values["party_id"]).isdigit()
            else None,
            "walkin_party": ensure_walkin_party(business),
            "sale_modes": ((SALE_CREDIT, "نسیه"), (SALE_CASH, "نقدی"), (SALE_POS, "کارت‌خوان")),
            "ship_fields": SHIP_FIELDS,
            "editing_invoice": original,
            "can_add_party": has_business_permission(request.user, business, PERM_ADD_ACCOUNT),
            "cash_accounts": filter_financial_accounts(FinancialAccount.objects.filter(
                business=business, is_active=True, account_type=FinancialAccount.TYPE_CASH
            ), request.user, business).order_by("name"),
            "bank_accounts": filter_financial_accounts(FinancialAccount.objects.filter(
                business=business, is_active=True, account_type=FinancialAccount.TYPE_BANK
            ), request.user, business).order_by("name"),
            "can_change_price": can_change_sale_price(request.user, business),
            "warehouses": _form_warehouses(business, request.user),
        },
    )


@login_required
@require_POST
def invoice_form_preview_view(request: HttpRequest) -> HttpResponse:
    """Live preview for the invoice form: per-row amounts, totals and party balance (read-only)."""
    from apps.commerce.previews import invoice_form_preview

    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "no active business"}, status=400)
    require_business_permission(
        request.user, business, PERM_POST_DOCUMENT, resource_type="Invoice", ip_address=extract_client_ip(request)
    )
    rows = _invoice_rows_from_post(request.POST)
    return JsonResponse(
        invoice_form_preview(business=business, post=request.POST, rows=rows, unit=business.display_currency)
    )


@login_required
@require_GET
def party_search_view(request: HttpRequest) -> HttpResponse:
    """Party picker search (Fix-23): ?q=name-or-phone&role=customer|vendor."""
    from apps.commerce.previews import search_parties

    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "no active business"}, status=400)
    require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="Party")
    role = request.GET.get("role") if request.GET.get("role") in ("vendor", "all") else "customer"
    return JsonResponse(search_parties(business, request.GET.get("q", "")[:100], role))


@login_required
@require_GET
def item_search_view(request: HttpRequest) -> HttpResponse:
    """Item picker search (Fix-23): ?q=name-code-or-barcode&type=sales|purchase."""
    from apps.commerce.previews import search_items

    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "no active business"}, status=400)
    require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="Item")
    for_sale = request.GET.get("type", "sales") != "purchase"
    # Review 2: the picker shows item stock too — limit it to the member's
    # allowed warehouses, like the global search does.
    return JsonResponse(
        search_items(
            business,
            request.GET.get("q", "")[:100],
            business.display_currency,
            for_sale=for_sale,
            warehouse_ids=allowed_warehouse_ids(request.user, business),
        )
    )


def _quick_create_guard(request: HttpRequest):
    business, _ = get_request_business(request)
    if business is None:
        return None, JsonResponse({"error": "کسب‌وکار فعال انتخاب نشده است."}, status=400)
    if not has_business_permission(request.user, business, PERM_ADD_ACCOUNT):
        return None, JsonResponse({"error": "اجازهٔ تعریف شخص یا کالای جدید را ندارید."}, status=403)
    return business, None


@login_required
@require_POST
def party_quick_create_view(request: HttpRequest) -> HttpResponse:
    """Section 12-B: define a new person from inside a form; returns the picker row.

    Review 2 (architecture): the create accepts an optional client-generated
    ``request_key`` (stable per name+phone in the form). A request can commit
    server-side while its response is lost or rejected by the form's guard;
    retrying the same key returns the already-created party instead of a
    second one (Fix-13 slot; the key is content-bound, so the same key with
    different content is rejected). Without a key the endpoint behaves as
    before.

    Review 3 (architecture): the form sends the business that rendered it
    (``business_id``); a session-wide business switch after render must not
    silently land the party in the newly-active business — a mismatch is
    rejected before anything is created.
    """
    business, err = _quick_create_guard(request)
    if err is not None:
        return err
    raw_origin = (request.POST.get("business_id") or "").strip()
    if raw_origin.isdigit() and int(raw_origin) != business.id:
        return JsonResponse(
            {"error": "کسب‌وکار تغییر کرده است؛ صفحه را تازه‌کنید و دوباره تلاش کنید."},
            status=400,
        )
    clean_name = (request.POST.get("name") or "")[:150].strip()
    clean_phone = normalize_digits((request.POST.get("phone") or "")[:32])
    request_key = (request.POST.get("request_key") or "").strip()[:128] or None
    payload_hash = hashlib.sha256(f"party\x1f{clean_name}\x1f{clean_phone}".encode("utf-8")).hexdigest()
    try:
        with transaction.atomic():
            slot, is_dup = acquire_idempotency_slot(business, request_key, payload_hash)
            if is_dup and slot is not None and slot.result_id is not None:
                existing = Party.objects.filter(business=business, pk=slot.result_id).first()
                if existing is not None:
                    return JsonResponse({"id": existing.id, "name": existing.name, "phone": existing.phone})
            party = create_party(
                business=business,
                name=clean_name,
                phone=clean_phone,
                actor=request.user,
                ip_address=extract_client_ip(request),
            )
            complete_idempotency_slot(slot, "party", party.id)
    except ValidationError as exc:
        return JsonResponse({"error": form_error_message(exc)}, status=400)
    return JsonResponse({"id": party.id, "name": party.name, "phone": party.phone})


@login_required
@require_POST
def item_quick_create_view(request: HttpRequest) -> HttpResponse:
    """Section 12-B: define a new goods item (unit «عدد») from inside the invoice form."""
    from apps.commerce.previews import search_items
    from apps.inventory.services import create_item

    business, err = _quick_create_guard(request)
    if err is not None:
        return err
    name = (request.POST.get("name") or "").strip()[:150]
    try:
        item = create_item(
            business=business,
            item_type=Item.TYPE_GOODS,
            code=next_item_code(business),
            name=name,
            actor=request.user,
            ip_address=extract_client_ip(request),
        )
    except ValidationError as exc:
        return JsonResponse({"error": form_error_message(exc)}, status=400)
    for_sale = request.POST.get("type", "sales") != "purchase"
    rows = [r for r in search_items(business, item.code, business.display_currency, for_sale=for_sale)["results"] if r["id"] == item.id]
    return JsonResponse(rows[0] if rows else {"id": item.id, "name": item.name, "code": item.code, "unit": item.base_unit, "stock": "", "price": "", "units": []})


@login_required
@require_GET
def invoice_detail_view(request: HttpRequest, invoice_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="Invoice",
        resource_id=str(invoice_id),
        ip_address=extract_client_ip(request),
    )

    inv = get_object_or_404(
        Invoice.objects.select_related(
            "party", "fiscal_year", "journal_entry", "reference_invoice"
        ),
        pk=invoice_id,
        business=business,
    )
    lines = list(
        inv.lines.select_related("item", "expense_account", "reference_line").order_by("line_no")
    )
    preflight = (
        preflight_invoice(business=business, invoice=inv)
        if inv.status == Invoice.STATUS_DRAFT
        else None
    )

    ctx = {
        "business": business,
        "invoice": inv,
        "lines": lines,
        "preflight": preflight,
        "idempotency_key": str(uuid.uuid4()),
        "default_date": format_jalali(inv.effective_date, persian_digits=True),
        "section": _invoice_section(inv.invoice_type),
        "net_total_words": amount_in_words(inv.net_total_rial, business.display_currency),
        "unit_label": "تومان" if business.display_currency == "toman" else "ریال",
        "settlement_rows": None,
        "shipping_rows": shipping_rows(inv.shipping),
        "can_edit_invoice": inv.status == Invoice.STATUS_POSTED
        and not invoice_edit_block_reason(inv)
        and has_business_permission(request.user, business, PERM_POST_DOCUMENT)
        and has_business_permission(request.user, business, PERM_REVERSE_DOCUMENT),
        "replaced_by": inv.replaced_by.order_by("id").first(),
        "status_label": "پیش‌فاکتور" if inv.status == Invoice.STATUS_DRAFT else inv.get_status_display(),
        "reminder": reminder_for(business, "invoice", inv.id),
        "share_text": invoice_share_text(inv, business.display_currency) if inv.status != Invoice.STATUS_REVERSED else "",
        "show_warehouse": bool(inv.warehouse_id) and _many_warehouses(business),
        "public_links": __import__("apps.commerce.public_links", fromlist=["active_links_for_invoice"]).active_links_for_invoice(business, inv.id),
    }
    for hook in _INVOICE_DETAIL_CONTEXT_HOOKS:
        ctx.update(hook(business, inv))

    return render(
        request,
        "commerce/invoice_detail.html",
        ctx,
    )


@login_required
@require_GET
def invoice_preflight_view(request: HttpRequest, invoice_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "no active business"}, status=400)

    require_business_permission(
        request.user,
        business,
        PERM_POST_DOCUMENT,
        resource_type="Invoice",
        resource_id=str(invoice_id),
        ip_address=extract_client_ip(request),
    )
    inv = get_object_or_404(Invoice, pk=invoice_id, business=business)
    result = preflight_invoice(business=business, invoice=inv)
    if getattr(request, "htmx", False):
        return render(
            request,
            "commerce/partials/preflight_box.html",
            {"business": business, "invoice": inv, "preflight": result},
        )
    return JsonResponse(result)


@login_required
@require_POST
def invoice_post_draft_view(request: HttpRequest, invoice_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    inv = get_object_or_404(Invoice, pk=invoice_id, business=business)
    try:
        posted = post_invoice(
            business=business,
            actor=request.user,
            draft_invoice=inv,
            idempotency_key=request.POST.get("idempotency_key"),
            confirm_warnings=request.POST.get("confirm_warnings") in ("true", "on", "1"),
            ip_address=extract_client_ip(request),
        )
        messages.success(request, f"فاکتور شماره {to_persian_digits(posted.number)} قطعی شد.")
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    return redirect("commerce:invoice_detail", invoice_id=inv.pk)


@login_required
@require_POST
def invoice_reverse_view(request: HttpRequest, invoice_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    inv = get_object_or_404(Invoice, pk=invoice_id, business=business)
    require_business_permission(
        request.user,
        business,
        PERM_REVERSE_DOCUMENT,
        resource_type="Invoice",
        resource_id=str(inv.pk),
        ip_address=ip_addr,
    )
    try:
        # Batch 3 «حذف»: settlements are freed and the invoice is reversed with its own date.
        delete_invoice(invoice=inv, actor=request.user, reason=request.POST.get("reason", ""), ip_address=ip_addr)
        messages.success(request, f"فاکتور شماره {to_persian_digits(inv.number)} حذف شد. در «حذف‌شده‌ها» می‌ماند و بازگردانی می‌شود.")
    except (ValueError, ValidationError) as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    return redirect("commerce:invoice_detail", invoice_id=inv.pk)


@login_required
@require_http_methods(["GET", "POST"])
def invoice_return_create_view(request: HttpRequest, invoice_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_POST_DOCUMENT, resource_type="Invoice", ip_address=ip_addr
    )

    ref_inv = get_object_or_404(
        Invoice.objects.select_related("party"), pk=invoice_id, business=business
    )
    if ref_inv.status != Invoice.STATUS_POSTED or ref_inv.invoice_type not in (
        Invoice.TYPE_SALES,
        Invoice.TYPE_PURCHASE,
    ):
        messages.error(request, "فقط برای فاکتور خرید یا فروش قطعی می‌توان برگشت ثبت کرد.")
        return redirect("commerce:invoice_detail", invoice_id=ref_inv.pk)

    return_type = (
        Invoice.TYPE_SALES_RETURN
        if ref_inv.invoice_type == Invoice.TYPE_SALES
        else Invoice.TYPE_PURCHASE_RETURN
    )

    unit = business.display_currency
    ref_lines = []
    for ln in ref_inv.lines.select_related("item", "expense_account").order_by("line_no"):
        prev_ret = int(
            InvoiceLine.objects.filter(
                reference_line=ln, invoice__status=Invoice.STATUS_POSTED
            ).aggregate(s=Sum("qty_milli"))["s"]
            or 0
        )
        rem = ln.qty_milli - prev_ret
        if rem > 0:
            ref_lines.append({"line": ln, "remaining_qty_milli": rem})

    data = request.POST if request.method == "POST" else {}
    form_values = {
        "effective_date_jalali": data.get("effective_date_jalali", format_jalali(today_tehran(), persian_digits=True)),
        "refunded_direct_cost": data.get("refunded_direct_cost", ""),
        "description": data.get("description", ""),
        "idempotency_key": data.get("idempotency_key", str(uuid.uuid4())),
    }
    typed = dict(zip(request.POST.getlist("reference_line_id"), request.POST.getlist("return_qty"))) if request.method == "POST" else {}
    for row in ref_lines:
        ln = row["line"]
        row["qty"] = typed.get(str(ln.id), "")[:40]
        # Fix-25: returns are typed in the original line's unit when the remainder converts exactly
        factor = (ln.item_snapshot or {}).get("factor_milli") or 1000
        if not ln.uses_alt_unit or (row["remaining_qty_milli"] * 1000) % factor:
            factor = 1000
        row["factor_milli"] = factor
        row["remaining_in_unit_milli"] = row["remaining_qty_milli"] * 1000 // factor
        row["remaining_text"] = to_persian_digits(format_qty_milli(row["remaining_in_unit_milli"])).translate(_FA_SEPARATORS)
        row["name"] = ln.item.name if ln.item_id else (
            ln.expense_account.name if ln.expense_account_id else "—"
        )
        row["unit"] = (ln.display_unit if factor != 1000 else ln.item.base_unit) if ln.item_id else ""
        row["price_in_unit_rial"] = ln.display_unit_price_rial if factor != 1000 else ln.unit_price_rial
        row["orig_qty_in_unit"] = ln.qty_in_unit_milli if factor != 1000 else ln.qty_milli
    section = _invoice_section(ref_inv.invoice_type)
    error_message = ""

    if request.method == "POST":
        action = request.POST.get("action", "review")
        try:
            eff_date = parse_form_date(form_values["effective_date_jalali"], label="تاریخ برگشت")
            refunded_dc = (
                parse_form_amount(form_values["refunded_direct_cost"], unit, label="کرایهٔ بازپرداخت‌شده")
                if return_type == Invoice.TYPE_PURCHASE_RETURN
                else 0
            )
            line_inputs: list[InvoiceLineInput] = []
            chosen = []
            for idx, row in enumerate(ref_lines, start=1):
                if not normalize_digits(row["qty"]).strip(" 0.٫"):
                    continue
                q_in_unit = parse_form_qty(row["qty"], label="تعداد برگشتی", row=idx)
                if q_in_unit > row["remaining_in_unit_milli"]:
                    raise FormInputError(f"{row_prefix(idx)}تعداد برگشتی از ماندهٔ قابل برگشت ({row['remaining_text']}) بیشتر است.")
                if (q_in_unit * row["factor_milli"]) % 1000:
                    raise FormInputError(f"{row_prefix(idx)}تبدیل این تعداد به واحد پایه دقیق نیست.")
                q_milli = q_in_unit * row["factor_milli"] // 1000
                line_inputs.append(InvoiceLineInput(reference_line=row["line"].id, qty_milli=q_milli))
                chosen.append((row, q_milli, q_in_unit))
            if not line_inputs:
                raise FormInputError("دست‌کم برای یک قلم تعداد برگشتی وارد کنید.")

            if action == "post":
                ret_inv = post_invoice(
                    business=business,
                    invoice_type=return_type,
                    effective_date=eff_date,
                    party=ref_inv.party,
                    lines=line_inputs,
                    reference_invoice=ref_inv,
                    refunded_direct_cost_rial=refunded_dc,
                    description=form_values["description"],
                    idempotency_key=form_values["idempotency_key"],
                    confirm_warnings=request.POST.get("confirm_warnings") in ("true", "on", "1"),
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"فاکتور برگشت شماره {to_persian_digits(ret_inv.number)} ثبت قطعی شد.")
                return redirect("commerce:invoice_detail", invoice_id=ret_inv.pk)
            if action == "review":
                preflight = preflight_invoice(
                    business=business,
                    invoice_type=return_type,
                    effective_date=eff_date,
                    party=ref_inv.party,
                    lines=line_inputs,
                    refunded_direct_cost_rial=refunded_dc,
                    reference_invoice=ref_inv,
                )
                from apps.inventory.models import StockBalance

                sign = 1 if return_type == Invoice.TYPE_SALES_RETURN else -1
                stock_effects = []
                for row, q_milli, _q_in_unit in chosen:
                    item = row["line"].item
                    if item is None or item.item_type != Item.TYPE_GOODS:
                        continue
                    before = int(
                        StockBalance.objects.filter(business=business, item=item).aggregate(s=Sum("qty_milli"))["s"] or 0
                    )
                    stock_effects.append(
                        {"name": item.name, "unit": item.base_unit, "before": before, "after": before + sign * q_milli,
                         "negative": before + sign * q_milli < 0}
                    )
                net_total = (preflight.get("summary") or {}).get("net_total_rial")
                return render(
                    request,
                    "commerce/invoice_return_review.html",
                    {
                        "business": business,
                        "ref_invoice": ref_inv,
                        "return_type": return_type,
                        "section": section,
                        "form_values": form_values,
                        "chosen": [{"row": row, "qty_milli": q_unit} for row, _q, q_unit in chosen],
                        "all_rows": ref_lines,
                        "stock_effects": stock_effects,
                        "preflight": preflight,
                        "unit": unit,
                        "effective_date": eff_date,
                        "net_total_rial": net_total,
                        "net_total_words": amount_in_words(net_total, unit) if net_total is not None else "",
                        "refunded_dc": refunded_dc,
                    },
                )
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    return render(
        request,
        "commerce/invoice_return_form.html",
        {
            "business": business,
            "ref_invoice": ref_inv,
            "return_type": return_type,
            "ref_lines": ref_lines,
            "section": section,
            "form_values": form_values,
            "unit_label": "تومان" if unit == "toman" else "ریال",
            "error_message": error_message,
        },
    )


@login_required
@require_GET
def invoice_print_view(request: HttpRequest, invoice_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="Invoice",
        resource_id=str(invoice_id),
        ip_address=extract_client_ip(request),
    )
    inv = get_object_or_404(
        Invoice.objects.select_related("party", "fiscal_year"),
        pk=invoice_id,
        business=business,
    )
    lines = list(inv.lines.select_related("item", "expense_account").order_by("line_no"))
    return render(
        request,
        "commerce/invoice_print.html",
        {
            "business": business,
            "invoice": inv,
            "lines": lines,
            "net_total_words": amount_in_words(inv.net_total_rial, business.display_currency),
            "shipping_rows": shipping_rows(inv.shipping),
            "party_balances": invoice_party_balances(inv),
        },
    )

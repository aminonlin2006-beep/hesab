"""Views for Stage 6 Reporting Hub, KPI Dashboard, Exports, Safe Staged Imports, and Portable ZIP."""

from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods

import datetime
from apps.commerce.models import Party
from apps.core.context_processors import get_request_business
from apps.core.listing import account_number_norm_expr
from apps.core.member_limits import allowed_warehouse_ids
from apps.core.models import Business
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_FULL_EXPORT,
    PERM_LOCK_AND_CLOSE,
    PERM_MANUAL_JOURNAL,
    PERM_VIEW_PROFIT_COST,
    PERM_VIEW_REPORTS,
)
from apps.core.services import (
    extract_client_ip,
    has_business_permission,
    require_business_permission,
)
from apps.core.simple_mode import simple_mode_lock_redirect
from apps.core.types import format_jalali, jalali_to_gregorian
from apps.ledger.models import FiscalYear
from apps.ledger.services import create_fiscal_year
from apps.reporting.closing import (
    close_fiscal_year,
    preview_close_fiscal_year,
    reopen_fiscal_year,
)
from apps.reporting.exporters import build_portable_export_zip, export_report_bytes
from apps.reporting.importers import commit_import_batch, stage_import_file
from apps.reporting.models import ImportBatch
from apps.reporting.reconciliation import control_reconciliation_report
from apps.reporting.statement import enrich_statement
from apps.reporting.services import (
    cash_bank_summary_report,
    dashboard_kpis,
    gross_profit_report,
    inventory_rebuild_report,
    inventory_status_report,
    negative_provisional_stock_report,
    open_invoices_report,
    party_aging_report,
    party_balances_report,
    party_statement_report,
    sales_purchase_report,
    simple_balance_sheet_report,
    simple_income_statement_report,
    unallocated_advances_report,
)


def _active_business_or_redirect(request: HttpRequest) -> Business | None:
    business, _ = get_request_business(request)
    return business


def _resolve_fy_and_dates(request: HttpRequest, business: Business):
    fiscal_years = list(FiscalYear.objects.filter(business=business).order_by("-start_date"))
    fy = None
    fy_id = request.GET.get("fiscal_year")
    if fy_id and fy_id.isdigit():
        fy = next((f for f in fiscal_years if f.id == int(fy_id)), None)
    if fy is None:
        fy = next((f for f in fiscal_years if f.status == FiscalYear.STATUS_OPEN), None) or (
            fiscal_years[0] if fiscal_years else None
        )

    date_from = None
    date_to = None
    error = ""
    raw_from = (request.GET.get("date_from") or "").strip()
    raw_to = (request.GET.get("date_to") or "").strip()
    try:
        if raw_from:
            date_from = jalali_to_gregorian(raw_from)
        if raw_to:
            date_to = jalali_to_gregorian(raw_to)
    except ValueError:
        error = "فرمت تاریخ شمسی نامعتبر است (مثال: 1403/01/01)."
    return fiscal_years, fy, date_from, date_to, error, raw_from, raw_to


@login_required
@require_GET
def dashboard_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="Dashboard", ip_address=ip_addr
    )
    return redirect("core:dashboard")


@login_required
@require_GET
def report_hub_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="ReportHub",
        ip_address=extract_client_ip(request),
    )
    from django.urls import reverse

    return redirect(f"{reverse('core:dashboard')}#section-reports")


# --------------------------------------------------------------------------- pickers (phase 6)
GLOBAL_SEARCH_LIMIT = 5


@login_required
@require_GET
def global_search_view(request: HttpRequest) -> HttpResponse:
    """Global search (phase 6): one query across parties, items, invoices,
    cheques and financial accounts. Grouped results, 5 per group, with
    per-group totals and has_more; the header component renders them."""
    from django.db.models import Q
    from django.http import JsonResponse
    from django.urls import reverse

    from apps.commerce.models import Invoice
    from apps.commerce.previews import search_items, search_parties
    from apps.core.listing import fa_money, persian_search_expr
    from apps.core.types import format_jalali, normalize_digits, normalize_search_text, to_persian_digits
    from apps.treasury.models import Cheque, FinancialAccount

    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "no active business"}, status=400)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="Search", ip_address=extract_client_ip(request)
    )
    q = (request.GET.get("q", "") or "").strip()[:100]
    digits = normalize_digits(q)
    # Review 1: a one-digit query is a valid invoice number — the old header
    # search found invoice «1», the new one returned nothing (regression).
    # Only the invoice group runs for a one-digit query.
    one_digit = len(q) == 1 and digits.isdigit()
    if len(q) < 2 and not one_digit:
        return JsonResponse({"groups": [], "total": 0})
    unit = business.display_currency
    groups: list[dict] = []

    found = search_parties(business, q, "all")
    if len(q) >= 2 and found["results"]:
        groups.append(
            {
                "key": "parties",
                "label": "اشخاص",
                "total": found["total"],
                "has_more": found["total"] > GLOBAL_SEARCH_LIMIT,
                "items": [
                    {
                        "label": p["name"],
                        "sub": to_persian_digits(p["phone"]) if p["phone"] else "",
                        "url": reverse("reporting:parties") + f"?section=statement&party_id={p['id']}",
                    }
                    for p in found["results"][:GLOBAL_SEARCH_LIMIT]
                ],
            }
        )

    items = search_items(
        business, q, unit, for_sale=True, warehouse_ids=allowed_warehouse_ids(request.user, business)
    )
    if len(q) >= 2 and items["results"]:
        groups.append(
            {
                "key": "items",
                "label": "کالا و خدمات",
                "total": items["total"],
                "has_more": items["total"] > GLOBAL_SEARCH_LIMIT,
                "items": [
                    {
                        "label": it["name"],
                        "sub": f"{it['code']} · {it['stock']}",
                        "url": reverse("inventory:item_kardex", args=[it["id"]]),
                    }
                    for it in items["results"][:GLOBAL_SEARCH_LIMIT]
                ],
            }
        )

    norm_q = normalize_search_text(q)
    inv_qs = (
        Invoice.objects.filter(business=business)
        .select_related("party")
        .annotate(_norm_party=persian_search_expr("party__name"))
    )
    if digits.isdigit():
        inv_qs = inv_qs.filter(Q(number=int(digits)) | Q(_norm_party__icontains=norm_q))
    else:
        inv_qs = inv_qs.filter(Q(_norm_party__icontains=norm_q))
    inv_total = inv_qs.count()
    if inv_total:
        groups.append(
            {
                "key": "invoices",
                "label": "فاکتورها",
                "total": inv_total,
                "has_more": inv_total > GLOBAL_SEARCH_LIMIT,
                "items": [
                    {
                        "label": f"{inv.get_invoice_type_display()} {to_persian_digits(inv.number) if inv.number else '—'} — {inv.party.name}",
                        "sub": f"{format_jalali(inv.effective_date, persian_digits=True)} · {fa_money(inv.net_total_rial, unit)}",
                        "url": reverse("commerce:invoice_detail", args=[inv.id]),
                    }
                    for inv in inv_qs.order_by("-effective_date", "-id")[:GLOBAL_SEARCH_LIMIT]
                ],
            }
        )

    ch_qs = (
        Cheque.objects.filter(business=business)
        .select_related("party")
        .annotate(_norm_party=persian_search_expr("party__name"), _norm_bank=persian_search_expr("bank_name"))
        .filter(
            Q(serial__icontains=digits)
            | Q(serial__icontains=q)
            | Q(_norm_bank__icontains=norm_q)
            | Q(_norm_party__icontains=norm_q)
        )
    )
    ch_total = ch_qs.count()
    if len(q) >= 2 and ch_total:
        groups.append(
            {
                "key": "cheques",
                "label": "چک‌ها",
                "total": ch_total,
                "has_more": ch_total > GLOBAL_SEARCH_LIMIT,
                "items": [
                    {
                        "label": f"چک {to_persian_digits(ch.serial)} — {ch.party.name}",
                        "sub": f"{ch.bank_name or ''} · سررسید {format_jalali(ch.due_date, persian_digits=True)}",
                        "url": reverse("treasury:cheque_detail", args=[ch.id]),
                    }
                    for ch in ch_qs.order_by("-due_date", "-id")[:GLOBAL_SEARCH_LIMIT]
                ],
            }
        )

    # Review 1 (CWE-203): the masked account number shows only the last 4
    # digits to users without view_profit_cost — searching the full number
    # would let them probe it. Such users may only match the visible suffix
    # (a query of at most 4 digits); the full number is searchable only
    # with the permission.
    # Review 2: normalise the STORED number too — numbers saved before
    # digit normalisation may hold Persian/Arabic digits, even mixed with
    # ASCII, which neither digit form of the query can match.
    can_view_full = has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST)
    if can_view_full:
        acc_qs = FinancialAccount.objects.filter(business=business).annotate(
            number_norm=account_number_norm_expr(), _norm_name=persian_search_expr("name")
        ).filter(Q(_norm_name__icontains=norm_q) | Q(number_norm__icontains=digits))
    elif digits and len(digits) <= 4:
        acc_qs = FinancialAccount.objects.filter(business=business).annotate(
            number_norm=account_number_norm_expr(), _norm_name=persian_search_expr("name")
        ).filter(Q(_norm_name__icontains=norm_q) | Q(number_norm__iendswith=digits))
    else:
        acc_qs = FinancialAccount.objects.filter(business=business).annotate(
            _norm_name=persian_search_expr("name")
        ).filter(Q(_norm_name__icontains=norm_q))
    acc_total = acc_qs.count()
    if len(q) >= 2 and acc_total:
        groups.append(
            {
                "key": "accounts",
                "label": "حساب‌های مالی",
                "total": acc_total,
                "has_more": acc_total > GLOBAL_SEARCH_LIMIT,
                "items": [
                    {
                        "label": acc.name,
                        "sub": acc.get_account_type_display(),
                        "url": reverse("treasury:account_turnover", args=[acc.id]),
                    }
                    for acc in acc_qs.order_by("account_type", "name")[:GLOBAL_SEARCH_LIMIT]
                ],
            }
        )

    return JsonResponse({"groups": groups, "total": sum(g["total"] for g in groups)})


@login_required
@require_GET
def account_search_view(request: HttpRequest) -> HttpResponse:
    """Chart-account picker (phase 6): the report filter's account select
    is a combobox now; search by code or name, same {results, total,
    has_more} shape as the other pickers."""
    from django.db.models import Q
    from django.http import JsonResponse

    from apps.core.listing import persian_search_expr
    from apps.core.types import normalize_digits, normalize_search_text
    from apps.ledger.models import Account

    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "no active business"}, status=400)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="Account", ip_address=extract_client_ip(request)
    )
    q = (request.GET.get("q", "") or "").strip()[:100]
    # Review 1: the turnover consumer only accepts detail (معین) accounts, so
    # the picker must not offer group/general ones; and the old turnover
    # context had no is_active filter — inactive detail accounts stay pickable.
    qs = Account.objects.filter(business=business, level=Account.LEVEL_SUBSIDIARY)
    if q:
        digits = normalize_digits(q)
        qs = qs.annotate(_norm_name=persian_search_expr("name")).filter(
            Q(_norm_name__icontains=normalize_search_text(q)) | Q(code__icontains=digits)
        )
    total = qs.count()
    rows = [
        {"id": a.id, "code": a.code, "name": a.name, "label": f"{a.code} — {a.name}"}
        for a in qs.order_by("code")[:20]
    ]
    return JsonResponse({"results": rows, "total": total, "has_more": total > len(rows)})


@login_required
@require_GET
def report_party_search_view(request: HttpRequest) -> HttpResponse:
    """Report filter picker (review 1, Major 7): viewer users (view_reports
    only) cannot use the commerce party_search endpoint — it requires
    PERM_POST_DOCUMENT. This endpoint is report-authorized instead, and it
    includes inactive parties, matching the report context (party_reports_view
    lists ALL parties in the business, not just active ones)."""
    from django.http import JsonResponse

    from apps.commerce.previews import search_parties

    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "no active business"}, status=400)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="Party", ip_address=extract_client_ip(request)
    )
    q = (request.GET.get("q", "") or "").strip()[:100]
    role = (request.GET.get("role", "") or "").strip()
    found = search_parties(business, q, role or "all", include_inactive=True)
    return JsonResponse({"results": found["results"], "total": found["total"], "has_more": found["has_more"]})


@login_required
@require_GET
def party_reports_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="PartyReport", ip_address=ip_addr
    )
    fiscal_years, fy, date_from, date_to, error, raw_from, raw_to = _resolve_fy_and_dates(request, business)
    parties = list(Party.objects.filter(business=business).order_by("-is_system", "name"))
    selected_party = None
    party_id = request.GET.get("party_id")
    if party_id and party_id.isdigit():
        selected_party = next((p for p in parties if p.id == int(party_id)), None)
    if selected_party is None and parties:
        selected_party = parties[0]

    balances = statement = open_invs = advances = aging = None
    if fy and not error:
        try:
            balances = party_balances_report(fiscal_year=fy, as_of_date=date_to)
            open_invs = open_invoices_report(fiscal_year=fy)
            advances = unallocated_advances_report(fiscal_year=fy)
            aging = party_aging_report(fiscal_year=fy, as_of_date=date_to)
            if selected_party is not None:
                statement = enrich_statement(
                    party_statement_report(
                        fiscal_year=fy, party=selected_party, date_from=date_from, date_to=date_to
                    ),
                    business=business,
                    detail=request.GET.get("detail") == "1",
                )
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)

    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and balances is not None:
        section = request.GET.get("section", "balances")
        if section == "statement" and statement is not None:
            headers = ["تاریخ", "نوع سند", "شماره", "شرح", "بدهکار", "بستانکار", "مانده", "تشخیص"]
            rows = [
                [
                    format_jalali(r["effective_date"], persian_digits=False),
                    r["doc_label"],
                    r["doc_number"],
                    r["description"],
                    r["debit"],
                    r["credit"],
                    r["balance"],
                    r["side"],
                ]
                for r in statement["rows"]
            ]
        else:
            headers = ["طرف‌حساب", "مانده دریافتنی (1104)", "مانده پرداختنی (2101)", "خالص"]
            rows = [
                [r["party"].name, r["ar_balance"], r["ap_balance"], r["net_balance"]]
                for r in balances["rows"]
            ]
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key=f"party_{section}",
            file_format=export_fmt,
            headers=headers,
            rows=rows,
            ip_address=ip_addr,
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="party_{section}.{ext}"'
        return resp

    # Phase 4 (UI redesign §5.2): paginate the balances, open-invoice and
    # aging tables (50/page); the Excel export above still covers every row.
    # The per-party statement is NOT paginated: its rows carry a running
    # balance, like kardex / account turnover (scoped out for the same reason).
    balances_pagination = open_pagination = aging_ar_pagination = aging_ap_pagination = None
    if balances is not None:
        from apps.core.listing import paginate_list

        bal_page, balances_pagination = paginate_list(
            request, balances["rows"], page_param="page_bal"
        )
        balances = {**balances, "rows": list(bal_page.object_list)}
    if open_invs is not None:
        open_page, open_pagination = paginate_list(
            request, open_invs["rows"], page_param="page_open"
        )
        open_invs = {**open_invs, "rows": list(open_page.object_list)}
    if aging is not None:
        ar_page, aging_ar_pagination = paginate_list(
            request, aging["ar_rows"], page_param="page_ar"
        )
        ap_page, aging_ap_pagination = paginate_list(
            request, aging["ap_rows"], page_param="page_ap"
        )
        aging = {
            **aging,
            "ar_rows": list(ar_page.object_list),
            "ap_rows": list(ap_page.object_list),
        }

    return render(
        request,
        "reporting/party_reports.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "parties": parties,
            "selected_party": selected_party,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "error": error,
            "party_section": request.GET.get("section", ""),
            "section_hidden": [("section", request.GET.get("section", "")), ("detail", request.GET.get("detail", ""))],
            "balances": balances,
            "balances_pagination": balances_pagination,
            "statement": statement,
            "balance_share_text": _balance_share(business, selected_party) if statement else "",
            "statement_public_links": __import__("apps.commerce.public_links", fromlist=["active_links_for_party"]).active_links_for_party(business, selected_party.id) if selected_party else [],
            "open_invs": open_invs,
            "open_pagination": open_pagination,
            "advances": advances,
            "aging": aging,
            "aging_ar_pagination": aging_ar_pagination,
            "aging_ap_pagination": aging_ap_pagination,
        },
    )


@login_required
@require_GET
def sales_purchase_report_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="SalesPurchaseReport", ip_address=ip_addr
    )
    can_view_profit = has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST)
    fiscal_years, fy, date_from, date_to, error, raw_from, raw_to = _resolve_fy_and_dates(request, business)
    kind = request.GET.get("kind", "")
    if kind not in {"sales", "purchase"}:
        kind = ""
    report = None
    if fy and not error:
        try:
            report = sales_purchase_report(fiscal_year=fy, date_from=date_from, date_to=date_to, kind=kind)
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)

    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and report is not None:
        headers = ["تاریخ", "نوع", "شماره", "شخص", "جمع ناخالص", "تخفیف کل", "جمع خالص"]
        rows = [
            [
                format_jalali(r["invoice"].effective_date, persian_digits=False),
                r["invoice"].get_invoice_type_display(),
                r["invoice"].number or "",
                r["invoice"].party.name,
                r["invoice"].gross_total_rial,
                r["total_discount_rial"],
                r["invoice"].net_total_rial,
            ]
            for r in report["invoices"]
        ]
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key="sales_purchase",
            file_format=export_fmt,
            headers=headers,
            rows=rows,
            ip_address=ip_addr,
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="sales_purchase.{ext}"'
        return resp

    # Phase 4 (UI redesign §5.2): paginate the two long tables (50/page);
    # the Excel export above still covers every row.
    display_invoices: list = []
    invoices_pagination = None
    display_items: list = []
    items_pagination = None
    if report is not None:
        from apps.core.listing import paginate_list

        invoices_page, invoices_pagination = paginate_list(request, report["invoices"])
        display_invoices = list(invoices_page.object_list)
        items_page, items_pagination = paginate_list(
            request, report["by_item"], page_param="page_item"
        )
        display_items = list(items_page.object_list)

    return render(
        request,
        "reporting/sales_purchase.html",
        {
            "report_kind": kind,
            "kind_hidden": [("kind", kind)],
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "error": error,
            "report": report,
            "display_invoices": display_invoices,
            "invoices_pagination": invoices_pagination,
            "display_items": display_items,
            "items_pagination": items_pagination,
            "can_view_profit": can_view_profit,
        },
    )


@login_required
@require_GET
def inventory_reports_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="InventoryReport", ip_address=ip_addr
    )
    can_view_profit = has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST)
    fiscal_years, fy, _, _, error, _, _ = _resolve_fy_and_dates(request, business)

    status_rep = neg_rep = rebuild_rep = None
    if fy and not error:
        status_rep = inventory_status_report(fiscal_year=fy)
        neg_rep = negative_provisional_stock_report(fiscal_year=fy)
        rebuild_rep = inventory_rebuild_report(fiscal_year=fy)

    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and status_rep is not None:
        if can_view_profit:
            headers = ["کد کالا", "نام کالا", "انبار", "واحد پایه", "موجودی (هزارم)", "میانگین موزون (ریال)", "ارزش (ریال)", "کسری منفی"]
            rows = [
                [
                    r["item"].code,
                    r["item"].name,
                    r["warehouse"].name,
                    r["item"].base_unit,
                    r["qty_milli"],
                    r["avg_unit_cost_rial"],
                    r["value_rial"],
                    r["uncovered_negative_qty_milli"],
                ]
                for r in status_rep["rows"]
            ]
        else:
            headers = ["کد کالا", "نام کالا", "انبار", "واحد پایه", "موجودی (هزارم)", "کسری منفی"]
            rows = [
                [
                    r["item"].code,
                    r["item"].name,
                    r["warehouse"].name,
                    r["item"].base_unit,
                    r["qty_milli"],
                    r["uncovered_negative_qty_milli"],
                ]
                for r in status_rep["rows"]
            ]
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key="inventory_status",
            file_format=export_fmt,
            headers=headers,
            rows=rows,
            ip_address=ip_addr,
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="inventory_status.{ext}"'
        return resp

    # Phase 3 (UI redesign §5.2): the stock table is the longest report
    # page (~46,231px on mobile) — paginate its rows for display. The
    # export above still uses the full row list.
    from apps.core.listing import paginate_list

    stock_rows, pagination = ([], None)
    if status_rep is not None:
        stock_rows, pagination = paginate_list(request, status_rep["rows"])

    return render(
        request,
        "reporting/inventory_reports.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "error": error,
            "status_rep": status_rep,
            "stock_rows": stock_rows,
            "pagination": pagination,
            "neg_rep": neg_rep,
            "rebuild_rep": rebuild_rep,
            "can_view_profit": can_view_profit,
        },
    )


@login_required
@require_GET
def cash_bank_report_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="CashBankReport", ip_address=ip_addr
    )
    fiscal_years, fy, date_from, date_to, error, raw_from, raw_to = _resolve_fy_and_dates(request, business)
    report = None
    if fy and not error:
        try:
            report = cash_bank_summary_report(fiscal_year=fy, date_from=date_from, date_to=date_to)
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)

    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and report is not None:
        headers = ["نوع", "عنوان", "ورودی دوره", "خروجی دوره", "مانده قطعی", "وجوه در راه", "وضعیت منفی"]
        rows = [
            [
                r["account"].get_account_type_display(),
                r["account"].name,
                r["period_inflow"],
                r["period_outflow"],
                r["settled_balance"],
                r["in_transit_balance"],
                "منفی" if r["is_negative"] else "عادی",
            ]
            for r in report["rows"]
        ]
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key="cash_bank_summary",
            file_format=export_fmt,
            headers=headers,
            rows=rows,
            ip_address=ip_addr,
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="cash_bank_summary.{ext}"'
        return resp

    return render(
        request,
        "reporting/cash_bank.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "error": error,
            "report": report,
        },
    )


@login_required
@require_GET
def management_reports_view(request: HttpRequest) -> HttpResponse:
    """Gross Profit, Simple Income Statement, and Balance Sheet (strictly blocked 403 for operators)."""
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_VIEW_PROFIT_COST,
        resource_type="ManagementReport",
        ip_address=ip_addr,
        action_label="view_management_profit_reports",
    )

    fiscal_years, fy, date_from, date_to, error, raw_from, raw_to = _resolve_fy_and_dates(request, business)
    group_by = request.GET.get("group_by", "month")
    gp_rep = inc_rep = bs_rep = None
    if fy and not error:
        try:
            gp_rep = gross_profit_report(
                fiscal_year=fy, date_from=date_from, date_to=date_to, group_by=group_by
            )
            inc_rep = simple_income_statement_report(
                fiscal_year=fy, date_from=date_from, date_to=date_to
            )
            bs_rep = simple_balance_sheet_report(fiscal_year=fy, as_of_date=date_to)
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)

    # Phase 3 (UI redesign §3): the export follows the visible section —
    # balance sheet and income statement had no Excel export at all, and
    # the old code exported gross-profit rows whatever the section was.
    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and gp_rep is not None:
        export_section = request.GET.get("section", "")
        if export_section == "balance" and bs_rep is not None:
            headers = ["بخش", "کد حساب", "نام حساب", "مبلغ (ریال)"]
            rows = (
                [["دارایی", r["code"], r["name"], r["amount"]] for r in bs_rep["asset_rows"]]
                + [["بدهی", r["code"], r["name"], r["amount"]] for r in bs_rep["liability_rows"]]
                + [["حقوق مالکانه", r["code"], r["name"], r["amount"]] for r in bs_rep["equity_rows"]]
                + [
                    ["سود (زیان) بسته‌نشده دوره جاری", "", "", bs_rep["unclosed_net_profit"]],
                    ["جمع دارایی‌ها", "", "", bs_rep["total_assets"]],
                    ["جمع بدهی‌ها و حقوق مالکانه", "", "", bs_rep["total_liabilities_and_equity"]],
                ]
            )
            report_key = "balance_sheet"
        elif export_section == "income" and inc_rep is not None:
            headers = ["شرح", "مبلغ (ریال)"]
            rows = (
                [[f"درآمد: {r['name']}", r["amount"]] for r in inc_rep["revenue_rows"]]
                + [[f"بهای تمام‌شده: {r['name']}", r["amount"]] for r in inc_rep["cogs_rows"]]
                + [[f"هزینه: {r['name']}", r["amount"]] for r in inc_rep["expense_rows"]]
                + [
                    ["جمع درآمدها", inc_rep["total_revenue"]],
                    ["جمع بهای تمام‌شده", inc_rep["total_cogs"]],
                    ["سود ناخالص", inc_rep["gross_profit"]],
                    ["جمع هزینه‌های عملیاتی", inc_rep["total_operating_expenses"]],
                    ["سود (زیان) خالص دوره", inc_rep["net_profit"]],
                ]
            )
            report_key = "income_statement"
        else:
            headers = ["کد کالا/خدمت", "عنوان", "نوع", "تعداد خالص (هزارم)", "فروش خالص", "بهای تمام‌شده", "سود ناخالص"]
            rows = [
                [
                    r["code"],
                    r["name"],
                    r["item_type"],
                    r["net_qty_milli"],
                    r["net_sales"],
                    r["cogs"],
                    r["gross_profit"],
                ]
                for r in gp_rep["item_rows"]
            ]
            report_key = "gross_profit"
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key=report_key,
            file_format=export_fmt,
            headers=headers,
            rows=rows,
            requires_profit_perm=True,
            ip_address=ip_addr,
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="{report_key}.{ext}"'
        return resp

    # Phase 3 (UI redesign §5.2): paginate the gross-profit-by-item table
    # (the long part of the profit & loss page) for display; the export
    # above still uses the full row list.
    from apps.core.listing import paginate_list

    gp_rows, pagination = ([], None)
    if gp_rep is not None:
        gp_rows, pagination = paginate_list(request, gp_rep["item_rows"])

    return render(
        request,
        "reporting/management_reports.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "group_by": group_by,
            "error": error,
            "gp_rep": gp_rep,
            "gp_rows": gp_rows,
            "pagination": pagination,
            "inc_rep": inc_rep,
            "bs_rep": bs_rep,
            "management_section": request.GET.get("section", ""),
            "section_hidden": [("section", request.GET.get("section", "")), ("group_by", group_by)],
        },
    )


@login_required
@require_GET
def reconciliation_report_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="ReconciliationReport", ip_address=ip_addr
    )
    locked = simple_mode_lock_redirect(request, business)
    if locked is not None:
        return locked
    fiscal_years, fy, _, _, error, _, _ = _resolve_fy_and_dates(request, business)
    report = control_reconciliation_report(fiscal_year=fy) if fy else None

    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx") and report is not None:
        headers = ["کد حساب", "نام حساب کنترلی", "مانده دفتر کل", "مانده معین/تفصیلی", "اختلاف", "وضعیت"]
        rows = [
            [
                it.code,
                it.name,
                it.ledger_balance,
                it.subledger_balance,
                it.diff,
                "تراز" if it.is_reconciled else "مغایرت",
            ]
            for it in report["items"]
        ]
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key="control_reconciliation",
            file_format=export_fmt,
            headers=headers,
            rows=rows,
            ip_address=ip_addr,
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="control_reconciliation.{ext}"'
        return resp

    return render(
        request,
        "reporting/reconciliation.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "error": error,
            "report": report,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def import_workflow_view(request: HttpRequest) -> HttpResponse:
    """Safe staged import workflow: upload -> preview -> confirm."""
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_ADD_ACCOUNT,
        resource_type="ImportBatch",
        ip_address=ip_addr,
        action_label="view_imports",
    )

    can_opening = has_business_permission(request.user, business, PERM_MANUAL_JOURNAL)
    selected_batch = None
    batch_id = request.GET.get("batch_id") or request.POST.get("batch_id")
    if batch_id and str(batch_id).isdigit():
        selected_batch = get_object_or_404(ImportBatch.objects.exclude(import_type=ImportBatch.TYPE_HISTORY), pk=int(batch_id), business=business)

    error_message = ""
    if request.method == "POST":
        action = request.POST.get("action", "stage")
        if action == "stage":
            import_type = request.POST.get("import_type", ImportBatch.TYPE_PARTIES)
            uploaded = request.FILES.get("import_file")
            raw_map = (request.POST.get("column_mapping_json") or "").strip()
            explicit_map = None
            try:
                if raw_map:
                    explicit_map = json.loads(raw_map)
                if uploaded is None:
                    raise ValidationError("انتخاب فایل CSV یا اکسل (.xlsx) الزامی است.")
                selected_batch = stage_import_file(
                    business=business,
                    import_type=import_type,
                    file_name=uploaded.name,
                    file_bytes=uploaded.read(),
                    actor=request.user,
                    column_mapping=explicit_map,
                    ip_address=ip_addr,
                )
                messages.success(request, "فایل با موفقیت پیش‌نمایش و بررسی شد (هنوز تغییری در داده‌ها اعمال نشده است).")
            except (ValidationError, json.JSONDecodeError, ValueError) as exc:
                error_message = exc.message if hasattr(exc, "message") else str(exc)
        elif action == "commit":
            if selected_batch is None:
                error_message = "دسته پیش‌نمایش یافت نشد."
            else:
                try:
                    selected_batch = commit_import_batch(
                        batch=selected_batch,
                        actor=request.user,
                        ip_address=ip_addr,
                    )
                    messages.success(request, "داده‌های تاییدشده با موفقیت در سیستم ثبت شدند.")
                except ValidationError as exc:
                    error_message = exc.message if hasattr(exc, "message") else str(exc)

    from apps.core.listing import paginate_list

    batches_qs = (
        ImportBatch.objects.filter(business=business)
        .exclude(import_type=ImportBatch.TYPE_HISTORY)
        .select_related("created_by")
        .order_by("-id")
    )
    batches_page, pagination = paginate_list(request, batches_qs)
    batches = list(batches_page.object_list)
    return render(
        request,
        "reporting/imports.html",
        {
            "business": business,
            "batches": batches,
            "pagination": pagination,
            "selected_batch": selected_batch,
            "can_opening": can_opening,
            "error_message": error_message,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def portable_export_view(request: HttpRequest) -> HttpResponse:
    """Full Portable Business Export page & ZIP download (strictly blocked 403 for operators)."""
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_FULL_EXPORT,
        resource_type="PortableExport",
        resource_id=str(business.pk),
        ip_address=ip_addr,
        action_label="portable_export_page",
    )

    if request.method == "POST" or request.GET.get("download") == "1":
        zip_bytes = build_portable_export_zip(
            business=business, actor=request.user, ip_address=ip_addr
        )
        resp = HttpResponse(zip_bytes, content_type="application/zip")
        resp["Content-Disposition"] = f'attachment; filename="hesabb_export_{business.id}.zip"'
        return resp

    return render(
        request,
        "reporting/portable_export.html",
        {
            "business": business,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def fiscal_year_close_view(request: HttpRequest, fy_id: int) -> HttpResponse:
    """Section 13 Pre-Close Checklist, P-19/P-20 Close, and Manager Reopen UI."""
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_LOCK_AND_CLOSE,
        resource_type="FiscalYear",
        resource_id=str(fy_id),
        ip_address=ip_addr,
        action_label="fiscal_year_close_view",
    )

    fy = get_object_or_404(FiscalYear, pk=fy_id, business=business)
    expected_next_start = fy.end_date + datetime.timedelta(days=1)
    candidate_next_fys = list(
        FiscalYear.objects.filter(business=business, start_date=expected_next_start).order_by("id")
    )

    error_message = ""
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            if action == "create_next_fy":
                next_name = (request.POST.get("next_name") or "").strip()
                raw_end = (request.POST.get("next_end_date_jalali") or "").strip()
                next_end = jalali_to_gregorian(raw_end)
                create_fiscal_year(
                    business=business,
                    name=next_name,
                    start_date=expected_next_start,
                    end_date=next_end,
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"سال مالی بعدی «{next_name}» ایجاد شد.")
                return redirect("reporting:fiscal_year_close", fy_id=fy.id)
            elif action == "close":
                next_id = request.POST.get("next_fiscal_year_id")
                next_fy = None
                if next_id and next_id.isdigit():
                    next_fy = FiscalYear.objects.filter(business=business, pk=int(next_id)).first()
                res = close_fiscal_year(
                    business=business,
                    fiscal_year=fy,
                    next_fiscal_year=next_fy,
                    confirm_warnings=(request.POST.get("confirm_warnings") == "1"),
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(
                    request,
                    f"سال مالی «{fy.name}» بسته شد و سند اختتامیه و سند افتتاحیه ثبت شدند (نسل {res['generation']}).",
                )
                return redirect("reporting:fiscal_year_close", fy_id=fy.id)
            elif action == "reopen":
                reason = request.POST.get("reason", "")
                reopen_fiscal_year(
                    business=business,
                    fiscal_year=fy,
                    reason=reason,
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"سال مالی «{fy.name}» بازگشایی شد و سند اختتامیه و سند افتتاحیه معکوس شدند.")
                return redirect("reporting:fiscal_year_close", fy_id=fy.id)
        except (ValidationError, ValueError) as exc:
            error_message = exc.message if hasattr(exc, "message") else str(exc)

    fy.refresh_from_db()
    checklist = preview_close_fiscal_year(
        business=business, fiscal_year=fy, actor=request.user, ip_address=ip_addr
    )
    next_fy = checklist["next_fiscal_year"]

    return render(
        request,
        "reporting/fiscal_year_close.html",
        {
            "business": business,
            "fy": fy,
            "next_fy": next_fy,
            "expected_next_start": expected_next_start,
            "candidate_next_fys": candidate_next_fys,
            "checklist": checklist,
            "error_message": error_message,
        },
    )


@login_required
@require_GET
def party_statement_print_view(request: HttpRequest, party_id: int) -> HttpResponse:
    """Section 12-2: A4 statement of one person (summary or with full detail), like the invoice print."""
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="PartyReport", resource_id=str(party_id), ip_address=ip_addr
    )
    party = get_object_or_404(Party, pk=party_id, business=business)
    fiscal_years, fy, date_from, date_to, error, raw_from, raw_to = _resolve_fy_and_dates(request, business)
    statement = None
    if fy and not error:
        try:
            statement = enrich_statement(
                party_statement_report(fiscal_year=fy, party=party, date_from=date_from, date_to=date_to),
                business=business,
                detail=request.GET.get("detail") == "1",
            )
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)
    from urllib.parse import urlencode

    from django.urls import reverse

    params = {"section": "statement", "party_id": party.id}
    for key in ("fiscal_year", "date_from", "date_to", "detail"):
        if request.GET.get(key):
            params[key] = request.GET[key]
    return render(
        request,
        "reporting/party_statement_print.html",
        {
            "business": business,
            "party": party,
            "fy": fy,
            "statement": statement,
            "error": error,
            "back_url": reverse("reporting:parties") + "?" + urlencode(params),
        },
    )


def _balance_share(business, party) -> str:
    """Batch 4: «ارسال مانده» text for the person whose statement is open."""
    if party is None or getattr(party, "is_system", False):
        return ""
    from apps.commerce.previews import party_balance_share_text

    return party_balance_share_text(business, party, business.display_currency)


# ---------------------------------------------------------------- batch 5: sample Excel files
IMPORT_TEMPLATES = {
    "parties": {
        "title": "اشخاص",
        "columns": ["نام", "تلفن", "مشتری", "تأمین‌کننده", "گروه", "شرایط پرداخت"],
        "samples": [["مشتری نمونه", "09121234567", "بله", "خیر", "خریداران عمده", "۳۰ روزه"],
                    ["تأمین‌کنندهٔ نمونه", "06142223344", "خیر", "بله", "", ""]],
        "help": [
            ("نام", "الزامی؛ نام شخص یا شرکت."),
            ("تلفن", "اختیاری."),
            ("مشتری / تأمین‌کننده", "بله یا خیر؛ اگر خالی بماند خودکار از اولین سند معلوم می‌شود."),
            ("گروه، شرایط پرداخت", "اختیاری."),
        ],
    },
    "items": {
        "title": "کالا و خدمات",
        "columns": ["نوع", "کد", "نام", "واحد", "قیمت فروش", "بارکد", "واحد فرعی", "ضریب تبدیل", "فقط صحیح"],
        "samples": [["goods", "101", "کالای نمونه", "عدد", "250000", "", "کارتن", "12", "بله"],
                    ["service", "201", "خدمت نمونه", "بار", "500000", "", "", "", "بله"]],
        "help": [
            ("نوع", "goods برای کالا، service برای خدمت."),
            ("کد", "یکتا؛ برای هر ردیف یک کد بنویسید."),
            ("نام، واحد", "الزامی؛ واحد مثل عدد، کیلوگرم، جعبه."),
            ("قیمت فروش", "به ریال، بدون جداکننده."),
            ("واحد فرعی، ضریب تبدیل", "اختیاری؛ مثلاً کارتن و ۱۲ یعنی هر کارتن ۱۲ عدد."),
            ("فقط صحیح", "بله اگر تعداد اعشاری ندارد."),
        ],
    },
    "opening_balance": {
        "title": "اطلاعات اول دوره",
        "columns": ["تاریخ", "نوع ردیف", "مرجع", "ماهیت", "مبلغ", "تعداد", "کد حساب", "شرح"],
        "samples": [["1405/01/01", "صندوق", "صندوق اصلی", "بدهکار", "50000000", "", "", "موجودی صندوق"],
                    ["1405/01/01", "طرف حساب", "مشتری نمونه", "بدهکار", "12000000", "", "", "طلب از مشتری"],
                    ["1405/01/01", "کالا", "101", "بدهکار", "30000000", "120", "", "موجودی اول دوره"]],
        "help": [
            ("تاریخ", "شمسی، مثل ۱۴۰۵/۰۱/۰۱."),
            ("نوع ردیف", "صندوق، بانک، طرف حساب، کالا یا حساب."),
            ("مرجع", "نام صندوق/بانک، نام شخص، کد کالا یا نام حساب."),
            ("ماهیت", "بدهکار یا بستانکار (طلب از کسی = بدهکار، بدهی به کسی = بستانکار)."),
            ("مبلغ", "به ریال، بدون جداکننده."),
            ("تعداد", "فقط برای کالا."),
            ("کد حساب", "فقط برای نوع «حساب»."),
        ],
    },
}


@login_required
@require_GET
def import_template_view(request: HttpRequest) -> HttpResponse:
    """«دانلود فایل نمونه»: an .xlsx with the right headers, sample rows and a help sheet."""
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    spec = IMPORT_TEMPLATES.get(request.GET.get("type", ""))
    if spec is None:
        return redirect("reporting:imports")
    wb = Workbook()
    ws = wb.active
    ws.title = "داده‌ها"
    ws.sheet_view.rightToLeft = True
    ws.append(spec["columns"])
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DBEAFE")
    for row in spec["samples"]:
        ws.append(row)
    for idx in range(1, len(spec["columns"]) + 1):
        ws.column_dimensions[ws.cell(row=1, column=idx).column_letter].width = 18
    guide = wb.create_sheet("راهنما")
    guide.sheet_view.rightToLeft = True
    guide.append(["ستون", "توضیح"])
    for cell in guide[1]:
        cell.font = Font(bold=True)
    for name, text in spec["help"]:
        guide.append([name, text])
    guide.append([])
    guide.append(["نکته", "ردیف‌های نمونه را پاک کنید و داده‌های خودتان را بنویسید؛ نام ستون‌ها را تغییر ندهید."])
    guide.column_dimensions["A"].width = 24
    guide.column_dimensions["B"].width = 80
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="hesabb-sample-{request.GET.get("type")}.xlsx"'
    return resp

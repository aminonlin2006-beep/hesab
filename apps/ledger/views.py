"""Ledger views: COA, FiscalYear + Lock Date, Manual Journal (P-21), Reversal, and Reports."""

from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.core.context_processors import get_request_business
from apps.core.permissions import (
    PERM_MANUAL_JOURNAL,
    PERM_POST_DOCUMENT,
    PERM_REVERSE_DOCUMENT,
    PERM_VIEW_PROFIT_COST,
    PERM_VIEW_REPORTS,
)
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.simple_mode import simple_mode_lock_redirect
from apps.core.types import format_jalali, jalali_to_gregorian, today_tehran
from apps.ledger.coa import CLOSING_ONLY_ACCOUNT_CODES, CONTROL_ACCOUNT_CODES
from apps.ledger.forms import (
    FiscalYearForm,
    LockDateForm,
    ReverseEntryForm,
    SubsidiaryAccountForm,
)
from apps.ledger.models import Account, FiscalYear, JournalEntry
from apps.ledger.reports import (
    account_turnover_report,
    general_journal_report,
    trial_balance_report,
)
from apps.ledger.services import (
    JournalLineInput,
    create_draft_journal_entry,
    create_fiscal_year,
    create_subsidiary_account,
    deactivate_account,
    post_journal_entry,
    reverse_journal_entry,
    seed_default_coa,
    set_lock_date,
)


def _active_business_or_redirect(request: HttpRequest):
    business, _ = get_request_business(request)
    return business


@login_required
@require_http_methods(["GET", "POST"])
def coa_list_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="Account", ip_address=ip_addr
    )

    if request.method == "POST":
        action = request.POST.get("action", "add")
        if action == "seed":
            seed_default_coa(business, request.user, ip_address=ip_addr)
            messages.success(request, "جدول پیش‌فرض حساب‌ها ایجاد یا به‌روزرسانی شد.")
            return redirect("ledger:coa_list")
        if action == "deactivate":
            acc = get_object_or_404(Account, pk=request.POST.get("account_id"), business=business)
            try:
                deactivate_account(account=acc, actor=request.user, ip_address=ip_addr)
                messages.success(request, f"حساب {acc.code} غیرفعال شد.")
            except ValidationError as exc:
                messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
            return redirect("ledger:coa_list")

        form = SubsidiaryAccountForm(request.POST, business=business)
        if form.is_valid():
            try:
                acc = create_subsidiary_account(
                    business=business,
                    parent_code=form.cleaned_data["parent_code"],
                    code=form.cleaned_data["code"],
                    name=form.cleaned_data["name"],
                    normal_balance=form.cleaned_data["normal_balance"],
                    actor=request.user,
                    ip_address=ip_addr,
                )
            except ValidationError as exc:
                form.add_error(None, exc.message if hasattr(exc, "message") else str(exc))
            else:
                messages.success(request, f"حساب معین {acc.code} - {acc.name} ثبت شد.")
                return redirect("ledger:coa_list")
    else:
        form = SubsidiaryAccountForm(business=business)

    accounts = Account.objects.filter(business=business).select_related("parent").order_by("code")
    return render(
        request,
        "ledger/coa_list.html",
        {
            "business": business,
            "accounts": accounts,
            "form": form,
            "control_codes": CONTROL_ACCOUNT_CODES,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def fiscal_years_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="FiscalYear", ip_address=ip_addr
    )

    fy_form = FiscalYearForm()
    lock_form = LockDateForm(
        initial={
            "lock_date_jalali": (
                format_jalali(business.lock_date, persian_digits=False)
                if business.lock_date
                else ""
            )
        }
    )

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create_fy":
            fy_form = FiscalYearForm(request.POST)
            if fy_form.is_valid():
                try:
                    fy = create_fiscal_year(
                        business=business,
                        name=fy_form.cleaned_data["name"],
                        start_date=fy_form.cleaned_data["start_date_jalali"],
                        end_date=fy_form.cleaned_data["end_date_jalali"],
                        actor=request.user,
                        ip_address=ip_addr,
                    )
                except ValidationError as exc:
                    fy_form.add_error(None, exc.message if hasattr(exc, "message") else str(exc))
                else:
                    messages.success(request, f"سال مالی «{fy.name}» ایجاد شد.")
                    return redirect("ledger:fiscal_years")
        elif action == "set_lock_date":
            lock_form = LockDateForm(request.POST)
            if lock_form.is_valid():
                try:
                    set_lock_date(
                        business=business,
                        lock_date=lock_form.cleaned_data["lock_date_jalali"],
                        reason=lock_form.cleaned_data["reason"],
                        actor=request.user,
                        ip_address=ip_addr,
                    )
                except ValidationError as exc:
                    lock_form.add_error(None, exc.message if hasattr(exc, "message") else str(exc))
                else:
                    messages.success(request, "تاریخ قفل اسناد به‌روزرسانی شد.")
                    return redirect("ledger:fiscal_years")

    fiscal_years = FiscalYear.objects.filter(business=business).order_by("-start_date")
    return render(
        request,
        "ledger/fiscal_years.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy_form": fy_form,
            "lock_form": lock_form,
        },
    )


@login_required
@require_GET
def journal_entry_list_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="JournalEntry",
        ip_address=extract_client_ip(request),
    )

    from django.db.models import F, Q, Sum
    from django.urls import reverse

    from apps.core.listing import chips, fa_date, fa_money, fa_number, parse_sort, section, status_badge
    from apps.core.types import normalize_digits

    entries = JournalEntry.objects.filter(business=business).select_related("fiscal_year", "created_by")
    status = request.GET.get("status", "")
    if status in (JournalEntry.STATUS_POSTED, JournalEntry.STATUS_DRAFT, JournalEntry.STATUS_REVERSED):
        entries = entries.filter(status=status)
    else:
        status = ""
    query = (request.GET.get("q") or "").strip()[:150]
    if query:
        normalized = normalize_digits(query)
        matches = Q(description__icontains=query)
        if normalized.isascii() and normalized.isdecimal() and len(normalized) <= 18:
            matches |= Q(number=int(normalized))
        entries = entries.filter(matches)
    # List-print fix: description-first rows + explicit sort. Default: newest
    # first. No name option — journal entries have no party.
    entry_sorts = {
        "date_desc": ("جدیدترین اول", ("-effective_date", F("number").desc(nulls_last=True), "-id")),
        "date_asc": ("قدیمی‌ترین اول", ("effective_date", F("number").asc(nulls_last=True), "id")),
        "number": ("شمارهٔ سند (صعودی)", (F("number").asc(nulls_last=True), "id")),
        "number_desc": ("شمارهٔ سند (نزولی)", (F("number").desc(nulls_last=True), "-id")),
        "amount_desc": ("مبلغ (بیشترین اول)", (F("total_debit").desc(nulls_last=True), F("number").desc(nulls_last=True), "-id")),
        "amount_asc": ("مبلغ (کمترین اول)", (F("total_debit").asc(nulls_last=True), F("number").asc(nulls_last=True), "id")),
    }
    sort_key, (_sort_label, sort_order) = parse_sort(request, entry_sorts, "date_desc")
    entries = list(entries.annotate(total_debit=Sum("lines__debit")).order_by(*sort_order)[:100])
    unit = business.display_currency
    records = []
    for e in entries:
        number_text = fa_number(e.number) if e.number else "پیش‌نویس"
        description = e.description[:80] or e.get_entry_role_display()
        records.append(
            {
                # List-print fix: the description is the row identity; the
                # document number is the muted second line.
                "title": description,
                "url": reverse("ledger:entry_detail", args=[e.id]),
                "meta": f"سند {number_text}",
                "date": fa_date(e.effective_date),
                "amount": fa_money(e.total_debit or 0, unit),
                "badge": status_badge(e.status, e.get_status_display()),
                "cells": [description, number_text, fa_date(e.effective_date), e.get_entry_role_display(), fa_money(e.total_debit or 0, unit)],
            }
        )
    base = reverse("ledger:entry_list")
    return render(
        request,
        "ledger/entry_list.html",
        {
            "business": business,
            "entries": entries,
            "records": records,
            "query": query,
            "status_chips": chips(base, "status", [("", "همه"), ("posted", "قطعی"), ("draft", "پیش‌نویس"), ("reversed", "معکوس‌شده")], status, keep={"q": query, "sort": sort_key}),
            "filter_hidden": [("status", status)],
            "list_columns": ["شرح", "شماره", "تاریخ", "نوع سند", "مبلغ"],
            "sort_options": [(key, label) for key, (label, _order) in entry_sorts.items()],
            "sort_current": sort_key,
            "section": section("accounting"),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def journal_entry_create_view(request: HttpRequest) -> HttpResponse:
    """Manual journal (P-21): form -> server review (totals, balance) -> post_journal_entry (unchanged)."""
    from apps.core.form_inputs import FormInputError, form_error_message, parse_form_amount, parse_form_date, row_prefix
    from apps.core.navigation import NAV_SECTIONS
    from apps.core.types import amount_in_words

    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_MANUAL_JOURNAL,
        resource_type="JournalEntry",
        ip_address=ip_addr,
        action_label="manual_journal_entry_form",
    )
    locked = simple_mode_lock_redirect(request, business)
    if locked is not None:
        return locked

    manual_accounts = list(
        Account.objects.filter(
            business=business,
            is_postable=True,
            is_active=True,
            control_dimension_type=Account.DIM_NONE,
        )
        .exclude(code__in=CONTROL_ACCOUNT_CODES | CLOSING_ONLY_ACCOUNT_CODES)
        .order_by("code")
    )
    accounts_by_code = {acc.code: acc for acc in manual_accounts}
    unit = business.display_currency
    section = next(sec for sec in NAV_SECTIONS if sec["id"] == "accounting")

    error_message = ""
    data = request.POST if request.method == "POST" else {}
    form_values = {
        "effective_date_jalali": data.get("effective_date_jalali", format_jalali(today_tehran(), persian_digits=True)),
        "description": data.get("description", ""),
        "idempotency_key": data.get("idempotency_key", str(uuid.uuid4())),
    }
    rows = [
        {"account": a, "debit": d[:40], "credit": c[:40], "description": t[:200]}
        for a, d, c, t in zip(
            data.getlist("line_account") if data else [],
            data.getlist("line_debit") if data else [],
            data.getlist("line_credit") if data else [],
            data.getlist("line_description") if data else [],
        )
    ] or [{"account": "", "debit": "", "credit": "", "description": ""} for _ in range(2)]

    if request.method == "POST":
        action = request.POST.get("action", "review")
        try:
            eff_date = parse_form_date(form_values["effective_date_jalali"], label="تاریخ سند")
            if not form_values["description"].strip():
                raise FormInputError("شرح سند را وارد کنید.")
            line_inputs: list[JournalLineInput] = []
            review_lines = []
            for idx, row in enumerate(rows, start=1):
                if not row["account"] and not row["debit"].strip() and not row["credit"].strip():
                    continue
                acc = accounts_by_code.get(row["account"])
                if acc is None:
                    raise FormInputError(f"{row_prefix(idx)}حساب را از فهرست انتخاب کنید.")
                d_val = parse_form_amount(row["debit"], unit, label="بدهکار", row=idx)
                c_val = parse_form_amount(row["credit"], unit, label="بستانکار", row=idx)
                if d_val and c_val:
                    raise FormInputError(f"{row_prefix(idx)}فقط یکی از بدهکار یا بستانکار را پر کنید.")
                if not d_val and not c_val:
                    raise FormInputError(f"{row_prefix(idx)}مبلغ بدهکار یا بستانکار را وارد کنید.")
                line_inputs.append(
                    JournalLineInput(account=acc.code, debit=d_val, credit=c_val, description=row["description"].strip())
                )
                review_lines.append({"account": acc, "debit": d_val, "credit": c_val, "description": row["description"].strip()})
            if len(line_inputs) < 2:
                raise FormInputError("سند دستی دست‌کم دو ردیف لازم دارد.")

            if action == "draft":
                entry = create_draft_journal_entry(
                    business=business,
                    effective_date=eff_date,
                    description=form_values["description"],
                    lines=line_inputs,
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, "پیش‌نویس سند ذخیره شد.")
                return redirect("ledger:entry_detail", entry_id=entry.pk)
            if action == "post":
                entry = post_journal_entry(
                    business=business,
                    effective_date=eff_date,
                    description=form_values["description"],
                    lines=line_inputs,
                    actor=request.user,
                    idempotency_key=form_values["idempotency_key"],
                    is_manual=True,
                    rule_code="P-21",
                    ip_address=ip_addr,
                )
                messages.success(request, f"سند شماره {entry.number} با موفقیت قطعی شد.")
                return redirect("ledger:entry_detail", entry_id=entry.pk)
            if action == "review":
                total_debit = sum(ln["debit"] for ln in review_lines)
                total_credit = sum(ln["credit"] for ln in review_lines)
                errors: list[str] = []
                if total_debit != total_credit:
                    gap = abs(total_debit - total_credit)
                    side = "بدهکار" if total_debit > total_credit else "بستانکار"
                    errors.append(f"سند تراز نیست: جمع {side} {_money_fa(gap, unit)} بیشتر است.")
                fy = FiscalYear.objects.filter(
                    business=business, start_date__lte=eff_date, end_date__gte=eff_date
                ).first()
                if fy is None or fy.status != FiscalYear.STATUS_OPEN:
                    errors.append("سال مالی باز متناظر با تاریخ سند یافت نشد.")
                if business.lock_date is not None and eff_date <= business.lock_date:
                    errors.append("تاریخ سند در بازه قفل‌شده قرار دارد.")
                return render(
                    request,
                    "ledger/entry_review.html",
                    {
                        "business": business,
                        "section": section,
                        "form_values": form_values,
                        "rows": rows,
                        "review_lines": review_lines,
                        "total_debit": total_debit,
                        "total_credit": total_credit,
                        "total_words": amount_in_words(total_debit, unit) if not errors else "",
                        "errors": errors,
                        "effective_date": eff_date,
                        "unit": unit,
                    },
                )
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    return render(
        request,
        "ledger/entry_form.html",
        {
            "business": business,
            "section": section,
            "accounts": manual_accounts,
            "form_values": form_values,
            "rows": rows,
            "error_message": error_message,
            "unit_label": "تومان" if unit == "toman" else "ریال",
        },
    )


def _money_fa(rials: int, unit: str) -> str:
    from apps.core.templatetags.hesabb_tags import fa_money

    return str(fa_money(rials, unit))


@login_required
@require_GET
def journal_entry_detail_view(request: HttpRequest, entry_id: int) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_PROFIT_COST,
        resource_type="JournalEntry",
        resource_id=str(entry_id),
        ip_address=extract_client_ip(request),
    )

    entry = get_object_or_404(
        JournalEntry.objects.select_related("fiscal_year", "created_by", "posted_by", "reversed_entry"),
        pk=entry_id,
        business=business,
    )
    lines = list(entry.lines.select_related("account").order_by("line_no", "id"))
    total_debit = sum(line.debit for line in lines)
    total_credit = sum(line.credit for line in lines)

    from apps.core.listing import section

    return render(
        request,
        "ledger/entry_detail.html",
        {
            "business": business,
            "entry": entry,
            "lines": lines,
            "total_debit": total_debit,
            "total_credit": total_credit,
            "default_date": format_jalali(entry.effective_date, persian_digits=True),
            "source_link": _entry_source_link(entry),
            "reversed_by": list(JournalEntry.objects.filter(reversed_entry=entry).order_by("id")),
            "section": section("accounting"),
        },
    )


def _entry_source_link(entry) -> tuple[str, str] | None:
    """(label, url) of the document a system-made entry came from."""
    from django.urls import reverse

    src, sid = entry.source_type or "", entry.source_id
    if not src:
        return None
    if src.startswith("invoice_") and sid:
        return ("فاکتور مبدأ", reverse("commerce:invoice_detail", args=[sid]))
    if src.startswith("cash_tx") and sid:
        return ("سند دریافت و پرداخت مبدأ", reverse("treasury:tx_detail", args=[sid]))
    if src.startswith("stock_count") and sid:
        return ("انبارگردانی مبدأ", reverse("inventory:stock_count_detail", args=[sid]))
    if src.startswith("party_adjustment") and sid:
        return ("اصلاح حساب شخص مبدأ", reverse("treasury:party_adjustment_detail", args=[sid]))
    if src.startswith("opening_batch"):
        return ("اطلاعات اول دوره", reverse("treasury:opening_balance"))
    if src.startswith("fiscal_year"):
        return ("سال مالی و بستن حساب‌ها", reverse("ledger:fiscal_years"))
    return None


@login_required
@require_POST
def journal_entry_post_draft_view(request: HttpRequest, entry_id: int) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    entry = get_object_or_404(JournalEntry, pk=entry_id, business=business)
    # Same permission post_journal_entry() enforces (PERM_MANUAL_JOURNAL for
    # manual/P-21 drafts, PERM_POST_DOCUMENT otherwise), checked here so the
    # simple-mode lock below never turns a 403 into a redirect.
    require_business_permission(
        request.user,
        business,
        PERM_MANUAL_JOURNAL if entry.rule_code in ("", "P-21") else PERM_POST_DOCUMENT,
        resource_type="JournalEntry",
        resource_id=str(entry.pk),
        ip_address=ip_addr,
        action_label="post_journal_entry",
    )
    locked = simple_mode_lock_redirect(request, business)
    if locked is not None:
        return locked
    draft_lines = [
        JournalLineInput(
            account=line.account,
            debit=line.debit,
            credit=line.credit,
            description=line.description,
            dimension_type=line.dimension_type,
            dimension_id=line.dimension_id,
            rule_code=line.rule_code,
        )
        for line in entry.lines.select_related("account").order_by("line_no", "id")
    ]

    try:
        posted = post_journal_entry(
            business=business,
            effective_date=entry.effective_date,
            description=entry.description,
            lines=draft_lines,
            actor=request.user,
            fiscal_year=entry.fiscal_year,
            is_manual=(entry.rule_code in ("", "P-21")),
            rule_code=entry.rule_code or "P-21",
            draft_entry=entry,
            ip_address=ip_addr,
        )
        messages.success(request, f"سند شماره {posted.number} قطعی شد.")
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    return redirect("ledger:entry_detail", entry_id=entry.pk)


@login_required
@require_POST
def journal_entry_reverse_view(request: HttpRequest, entry_id: int) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    entry = get_object_or_404(JournalEntry, pk=entry_id, business=business)
    # Hoisted from the invalid-form branch below (same call): the permission
    # must be checked before the simple-mode lock, whatever the form holds,
    # so a user without it still gets 403 instead of a redirect.
    require_business_permission(
        request.user,
        business,
        PERM_REVERSE_DOCUMENT,
        resource_type="JournalEntry",
        resource_id=str(entry.pk),
        ip_address=ip_addr,
    )
    locked = simple_mode_lock_redirect(request, business)
    if locked is not None:
        return locked
    form = ReverseEntryForm(request.POST)
    if not form.is_valid():
        messages.error(request, "لطفاً تاریخ معتبر و دلیل معکوس‌کردن را وارد کنید.")
        return redirect("ledger:entry_detail", entry_id=entry.pk)

    try:
        reversal = reverse_journal_entry(
            entry=entry,
            effective_date=form.cleaned_data["effective_date_jalali"],
            reason=form.cleaned_data["reason"],
            actor=request.user,
            ip_address=ip_addr,
        )
        messages.success(request, f"سند حذف شد (سند حذف به شماره {reversal.number}).")
        return redirect("ledger:entry_detail", entry_id=reversal.pk)
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
        return redirect("ledger:entry_detail", entry_id=entry.pk)


def _resolve_report_fy_and_dates(request: HttpRequest, business):
    fiscal_years = list(FiscalYear.objects.filter(business=business).order_by("-start_date"))
    if not fiscal_years:
        return fiscal_years, None, None, None, None

    fy_id = request.GET.get("fiscal_year")
    fy = None
    if fy_id and fy_id.isdigit():
        fy = next((f for f in fiscal_years if f.id == int(fy_id)), None)
    if fy is None:
        fy = next((f for f in fiscal_years if f.status == FiscalYear.STATUS_OPEN), fiscal_years[0])

    date_from = None
    date_to = None
    error = None
    raw_from = (request.GET.get("date_from") or "").strip()
    raw_to = (request.GET.get("date_to") or "").strip()
    try:
        if raw_from:
            date_from = jalali_to_gregorian(raw_from)
        if raw_to:
            date_to = jalali_to_gregorian(raw_to)
    except ValueError:
        error = "تاریخ واردشده نامعتبر است."
    return fiscal_years, fy, date_from, date_to, error


@login_required
@require_GET
def general_journal_report_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user, business, PERM_VIEW_PROFIT_COST, resource_type="Report", ip_address=extract_client_ip(request)
    )
    fiscal_years, fy, date_from, date_to, error = _resolve_report_fy_and_dates(request, business)
    report = None
    if fy and not error:
        try:
            report = general_journal_report(fiscal_year=fy, date_from=date_from, date_to=date_to)
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)

    return render(
        request,
        "ledger/report_journal.html",
        {"business": business, "fiscal_years": fiscal_years, "fy": fy, "report": report, "error": error},
    )


@login_required
@require_GET
def account_turnover_report_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user, business, PERM_VIEW_PROFIT_COST, resource_type="Report", ip_address=extract_client_ip(request)
    )
    accounts = list(
        Account.objects.filter(business=business, level=Account.LEVEL_SUBSIDIARY).order_by("code")
    )
    fiscal_years, fy, date_from, date_to, error = _resolve_report_fy_and_dates(request, business)

    acc_id = request.GET.get("account_id")
    selected_account = None
    if acc_id and acc_id.isdigit():
        selected_account = next((a for a in accounts if a.id == int(acc_id)), None)
    if selected_account is None and accounts:
        selected_account = accounts[0]

    report = None
    if fy and selected_account and not error:
        try:
            report = account_turnover_report(
                fiscal_year=fy, account=selected_account, date_from=date_from, date_to=date_to
            )
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)

    return render(
        request,
        "ledger/report_turnover.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "accounts": accounts,
            "selected_account": selected_account,
            "report": report,
            "error": error,
        },
    )


@login_required
@require_GET
def trial_balance_report_view(request: HttpRequest) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user, business, PERM_VIEW_PROFIT_COST, resource_type="Report", ip_address=extract_client_ip(request)
    )
    fiscal_years, fy, date_from, date_to, error = _resolve_report_fy_and_dates(request, business)

    raw_level = request.GET.get("level", "3")
    raw_cols = request.GET.get("columns", "6")
    level = int(raw_level) if raw_level in {"1", "2", "3", "4"} else 3
    columns = int(raw_cols) if raw_cols in {"2", "4", "6"} else 6

    # Review 2026-12-13: for a closed year the accountant can also see the
    # balance after the closing entry (income/expense zero, profit in 3103).
    fy_closed = bool(fy and fy.status == FiscalYear.STATUS_CLOSED)
    include_closing = fy_closed and request.GET.get("closing") == "1"
    closing_toggle_url = ""
    if fy_closed:
        q = request.GET.copy()
        if include_closing:
            q.pop("closing", None)
        else:
            q["closing"] = "1"
        closing_toggle_url = f"{request.path}?{q.urlencode()}"

    report = None
    if fy and not error:
        try:
            report = trial_balance_report(
                fiscal_year=fy, level=level, columns=columns, date_from=date_from, date_to=date_to,
                include_closing=include_closing,
            )
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)

    if report is not None:
        drill = _trial_balance_drill_urls(request, fy, report["rows"], level)
        report["rows"] = [{"row": r, "drill_url": u, **r.__dict__} for r, u in zip(report["rows"], drill)]

    return render(
        request,
        "ledger/report_trial_balance.html",
        {
            "business": business,
            "fiscal_years": fiscal_years,
            "fy": fy,
            "level": level,
            "columns": columns,
            "report": report,
            "error": error,
            "fy_closed": fy_closed,
            "include_closing": include_closing,
            "closing_toggle_url": closing_toggle_url,
        },
    )


def _trial_balance_drill_urls(request: HttpRequest, fy, rows, level: int) -> list[str]:
    """Where each trial-balance row opens (section 12-1), keeping year and period.

    group/general rows → the same report one level deeper; subsidiary rows → the account's
    general ledger; detail rows → the person's statement, the item's kardex or the
    cash/bank account's turnover.
    """
    from urllib.parse import urlencode

    from django.urls import reverse

    period = {"fiscal_year": fy.id}
    for key in ("date_from", "date_to"):
        if request.GET.get(key):
            period[key] = request.GET[key]
    urls: list[str] = []
    for r in rows:
        url = ""
        if level in (1, 2):
            params = {k: v for k, v in request.GET.items() if k not in ("level", "back", "export")}
            params["level"] = str(level + 1)
            url = reverse("ledger:report_trial_balance") + "?" + urlencode(params)
        elif level == 4 and r.dimension_type == "party" and r.dimension_id:
            url = reverse("reporting:parties") + "?" + urlencode(
                {"section": "statement", "party_id": r.dimension_id, **period}
            )
        elif level == 4 and r.dimension_type == "item" and r.dimension_id:
            url = reverse("inventory:item_kardex", args=[r.dimension_id])
        elif level == 4 and r.dimension_type in ("cash_account", "bank_account") and r.dimension_id:
            url = reverse("treasury:account_turnover", args=[r.dimension_id])
        elif r.account_id and r.account_level == Account.LEVEL_SUBSIDIARY:
            url = reverse("ledger:report_turnover") + "?" + urlencode({"account_id": r.account_id, **period})
        urls.append(url)
    return urls

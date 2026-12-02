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
    PERM_ADD_ACCOUNT,
    PERM_LOCK_AND_CLOSE,
    PERM_MANAGE_SETTINGS,
    PERM_MANUAL_JOURNAL,
    PERM_REVERSE_DOCUMENT,
    PERM_VIEW_PROFIT_COST,
    PERM_VIEW_REPORTS,
)
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import format_jalali, jalali_to_gregorian, parse_rial, today_tehran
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
            messages.success(request, "کدینگ پیش‌فرض با موفقیت ایجاد/به‌روزرسانی شد.")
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

    entries = (
        JournalEntry.objects.filter(business=business)
        .select_related("fiscal_year", "created_by")
        .order_by("-effective_date", "-id")[:100]
    )
    return render(
        request,
        "ledger/entry_list.html",
        {"business": business, "entries": entries},
    )


@login_required
@require_http_methods(["GET", "POST"])
def journal_entry_create_view(request: HttpRequest) -> HttpResponse:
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

    error_message = ""
    default_date_jalali = format_jalali(today_tehran(), persian_digits=False)
    form_values = {
        "effective_date_jalali": request.POST.get("effective_date_jalali", default_date_jalali),
        "description": request.POST.get("description", ""),
        "idempotency_key": request.POST.get("idempotency_key", str(uuid.uuid4())),
    }

    if request.method == "POST":
        action = request.POST.get("action", "post")
        account_codes = request.POST.getlist("line_account")
        debits = request.POST.getlist("line_debit")
        credits = request.POST.getlist("line_credit")
        descs = request.POST.getlist("line_description")

        try:
            eff_date = jalali_to_gregorian(form_values["effective_date_jalali"])
            line_inputs: list[JournalLineInput] = []
            for code, d_raw, c_raw, l_desc in zip(account_codes, debits, credits, descs):
                if not code and not d_raw.strip() and not c_raw.strip():
                    continue
                d_val = parse_rial(d_raw) if d_raw.strip() else 0
                c_val = parse_rial(c_raw) if c_raw.strip() else 0
                line_inputs.append(
                    JournalLineInput(
                        account=code,
                        debit=d_val,
                        credit=c_val,
                        description=l_desc.strip(),
                    )
                )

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
            else:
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
        except (ValueError, ValidationError) as exc:
            error_message = exc.message if hasattr(exc, "message") else str(exc)

    return render(
        request,
        "ledger/entry_form.html",
        {
            "business": business,
            "accounts": manual_accounts,
            "form_values": form_values,
            "error_message": error_message,
        },
    )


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

    reverse_form = ReverseEntryForm(
        initial={"effective_date_jalali": format_jalali(entry.effective_date, persian_digits=False)}
    )
    return render(
        request,
        "ledger/entry_detail.html",
        {
            "business": business,
            "entry": entry,
            "lines": lines,
            "total_debit": total_debit,
            "total_credit": total_credit,
            "reverse_form": reverse_form,
        },
    )


@login_required
@require_POST
def journal_entry_post_draft_view(request: HttpRequest, entry_id: int) -> HttpResponse:
    business = _active_business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    entry = get_object_or_404(JournalEntry, pk=entry_id, business=business)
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
    form = ReverseEntryForm(request.POST)
    if not form.is_valid():
        require_business_permission(
            request.user,
            business,
            PERM_REVERSE_DOCUMENT,
            resource_type="JournalEntry",
            resource_id=str(entry.pk),
            ip_address=ip_addr,
        )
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
        messages.success(request, f"سند معکوس به شماره {reversal.number} صادر شد.")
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

    report = None
    if fy and not error:
        try:
            report = trial_balance_report(
                fiscal_year=fy, level=level, columns=columns, date_from=date_from, date_to=date_to
            )
        except ValidationError as exc:
            error = exc.message if hasattr(exc, "message") else str(exc)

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
        },
    )

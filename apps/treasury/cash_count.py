"""Batch 5-B: daily cash count («تسویهٔ روزانهٔ صندوق») and the petty-cash report («تنخواه‌ها»).

A count compares the cash actually counted in a box with its book balance at the end of a day.
A difference is posted as a receipt/payment with a free counter account (the same document as
«سایر دریافت و پرداخت»): shortage → 6108 «سایر هزینه‌ها», overage → 4201 «سایر درآمدها».
Deleting a count deletes that document too.
"""
from __future__ import annotations

import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.core.context_processors import get_request_business
from apps.core.form_inputs import form_error_message, parse_form_amount, parse_form_date
from apps.core.listing import fa_date, fa_money, section
from apps.core.member_limits import check_financial_account_allowed, filter_financial_accounts
from apps.core.models import AuditEvent, Business, User
from apps.core.permissions import (
    PERM_MANUAL_JOURNAL,
    PERM_POST_DOCUMENT,
    PERM_REVERSE_DOCUMENT,
    PERM_VIEW_REPORTS,
)
from apps.core.services import (
    extract_client_ip,
    has_business_permission,
    record_audit_event,
    require_business_permission,
)
from apps.core.types import format_jalali, today_tehran
from apps.ledger.models import FiscalYear
from apps.treasury.models import CashCount, CashMovement, CashTransaction, FinancialAccount

SHORTAGE_ACCOUNT = "6108"
OVERAGE_ACCOUNT = "4201"


def book_balance_at(fa: FinancialAccount, day: datetime.date) -> int:
    """Settled balance of a box at the end of `day`."""
    qs = CashMovement.objects.filter(
        business_id=fa.business_id, financial_account=fa, bucket=CashMovement.BUCKET_SETTLED, effective_date__lte=day
    )
    in_sum = int(qs.filter(direction=CashMovement.DIR_IN).aggregate(s=Sum("amount_rial"))["s"] or 0)
    out_sum = int(qs.filter(direction=CashMovement.DIR_OUT).aggregate(s=Sum("amount_rial"))["s"] or 0)
    return in_sum - out_sum


def post_cash_count(
    *,
    business: Business,
    financial_account: FinancialAccount,
    count_date: datetime.date,
    counted_rial: int,
    actor: User,
    note: str = "",
    confirm_warnings: bool = False,
    ip_address: str | None = None,
) -> CashCount:
    require_business_permission(actor, business, PERM_POST_DOCUMENT, resource_type="CashCount",
                                ip_address=ip_address, action_label="post_cash_count")
    from apps.treasury.services import post_cash_transaction

    fa = financial_account
    if fa is None or fa.business_id != business.id or fa.account_type != FinancialAccount.TYPE_CASH or not fa.is_active:
        raise ValidationError("صندوق را انتخاب کنید.")
    check_financial_account_allowed(actor, business, fa)
    if isinstance(counted_rial, (float, bool)) or not isinstance(counted_rial, int) or counted_rial < 0:
        raise ValidationError("مبلغ شمارش‌شده را درست بنویسید.")
    if count_date > today_tehran():
        raise ValidationError("تاریخ شمارش نمی‌تواند در آینده باشد.")
    fy = FiscalYear.objects.filter(business=business, start_date__lte=count_date, end_date__gte=count_date).first()
    if fy is None or fy.status != FiscalYear.STATUS_OPEN:
        raise ValidationError("سال مالی باز برای این تاریخ پیدا نشد.")
    from apps.core.locking import acquire_posting_locks

    with transaction.atomic():
        acquire_posting_locks(business_id=business.id, fiscal_year_id=fy.id, financial_account_ids=[fa.id])
        system = book_balance_at(fa, count_date)
        diff = counted_rial - system
        tx = None
        if diff:
            if not has_business_permission(actor, business, PERM_MANUAL_JOURNAL):
                raise ValidationError("ثبت کسری یا اضافهٔ صندوق را مدیر یا حسابدار انجام دهد.")
            label = "کسری صندوق" if diff < 0 else "اضافهٔ صندوق"
            tx = post_cash_transaction(
                business=business,
                tx_type=CashTransaction.TX_FREE_CASH_ENTRY,
                free_direction=CashTransaction.FREE_OUT if diff < 0 else CashTransaction.FREE_IN,
                effective_date=count_date,
                amount_rial=abs(diff),
                financial_account=fa,
                contra_account=SHORTAGE_ACCOUNT if diff < 0 else OVERAGE_ACCOUNT,
                description=f"{label} — شمارش {fa.name} در {format_jalali(count_date)}" + (f" — {note.strip()}" if note.strip() else ""),
                confirm_warnings=confirm_warnings,
                actor=actor,
                ip_address=ip_address,
            )
        count = CashCount.objects.create(
            business=business,
            fiscal_year=fy,
            financial_account=fa,
            count_date=count_date,
            system_balance_rial=system,
            counted_rial=counted_rial,
            difference_rial=diff,
            cash_tx=tx,
            note=(note or "").strip()[:255],
            created_by=actor,
        )
        record_audit_event(
            event_type="cash_count_posted",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="CashCount",
            resource_id=str(count.pk),
            details={"box": fa.name, "system": system, "counted": counted_rial, "difference": diff},
            ip_address=ip_address,
        )
    return count


def reverse_cash_count(*, count: CashCount, actor: User, ip_address: str | None = None) -> CashCount:
    business = count.business
    require_business_permission(actor, business, PERM_REVERSE_DOCUMENT, resource_type="CashCount",
                                resource_id=str(count.pk), ip_address=ip_address, action_label="reverse_cash_count")
    from apps.treasury.services import reverse_cash_transaction

    with transaction.atomic():
        locked = CashCount.objects.select_for_update().get(pk=count.pk)
        if locked.status != CashCount.STATUS_POSTED:
            raise ValidationError("این شمارش پیش‌تر حذف شده است.")
        if locked.cash_tx_id:
            tx = CashTransaction.objects.get(pk=locked.cash_tx_id)
            if tx.status == CashTransaction.STATUS_POSTED:
                reverse_cash_transaction(tx=tx, effective_date=max(tx.effective_date, locked.count_date),
                                         reason="حذف شمارش صندوق", actor=actor, confirm_warnings=True,
                                         ip_address=ip_address)
        locked.status = CashCount.STATUS_REVERSED
        locked.save(update_fields=["status"])
        record_audit_event(
            event_type="cash_count_reversed",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="CashCount",
            resource_id=str(locked.pk),
            details={"box": locked.financial_account.name},
            ip_address=ip_address,
        )
    count.refresh_from_db()
    return count


# --------------------------------------------------------------------------- views
@login_required
@require_http_methods(["GET", "POST"])
def cash_count_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    ip_addr = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="CashCount", ip_address=ip_addr)
    unit = business.display_currency
    boxes = list(filter_financial_accounts(
        FinancialAccount.objects.filter(business=business, is_active=True, account_type=FinancialAccount.TYPE_CASH),
        request.user, business,
    ).order_by("name"))
    form = {
        "financial_account_id": request.POST.get("financial_account_id", request.GET.get("box", str(boxes[0].id) if boxes else "")),
        "count_date_jalali": request.POST.get("count_date_jalali", format_jalali(today_tehran(), persian_digits=True)),
        "counted": request.POST.get("counted", ""),
        "note": request.POST.get("note", ""),
    }
    error_message = ""
    preview = None
    if request.method == "POST":
        try:
            fa = next((b for b in boxes if str(b.id) == str(form["financial_account_id"])), None)
            if fa is None:
                raise ValidationError("صندوق را انتخاب کنید.")
            day = parse_form_date(form["count_date_jalali"], label="تاریخ شمارش")
            counted = parse_form_amount(form["counted"], unit, label="شمارش واقعی")
            if request.POST.get("action") == "post":
                count = post_cash_count(
                    business=business, financial_account=fa, count_date=day, counted_rial=counted,
                    note=form["note"], confirm_warnings=request.POST.get("confirm_warnings") in ("on", "true", "1"),
                    actor=request.user, ip_address=ip_addr,
                )
                if count.difference_rial == 0:
                    messages.success(request, "شمارش ثبت شد؛ صندوق با دفتر برابر است.")
                else:
                    kind = "کسری" if count.difference_rial < 0 else "اضافه"
                    messages.success(request, f"شمارش ثبت شد و {kind} {fa_money(abs(count.difference_rial), unit)} در حساب‌ها ثبت شد.")
                return redirect(reverse("treasury:cash_count_list") + f"?box={fa.id}")
            system = book_balance_at(fa, day)
            diff = counted - system
            preview = {
                "box": fa.name,
                "date": fa_date(day),
                "system": fa_money(system, unit),
                "counted": fa_money(counted, unit),
                "diff": fa_money(abs(diff), unit),
                "diff_kind": "برابر" if diff == 0 else ("کسری" if diff < 0 else "اضافه"),
                "diff_sign": diff,
                "needs_manager": diff != 0 and not has_business_permission(request.user, business, PERM_MANUAL_JOURNAL),
            }
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)
    counts = list(CashCount.objects.filter(business=business).select_related("financial_account", "cash_tx")
                  .order_by("-count_date", "-id")[:60])
    can_reverse = has_business_permission(request.user, business, PERM_REVERSE_DOCUMENT)
    records = []
    for c in counts:
        diff = c.difference_rial
        records.append({
            "title": f"{c.financial_account.name} — {fa_date(c.count_date)}",
            "url": reverse("treasury:tx_detail", args=[c.cash_tx_id]) if c.cash_tx_id else "",
            "meta": f"دفتر {fa_money(c.system_balance_rial, unit)} · شمارش {fa_money(c.counted_rial, unit)}",
            "date": "",
            "amount": "برابر" if diff == 0 else f"{'کسری' if diff < 0 else 'اضافه'} {fa_money(abs(diff), unit)}",
            "badge": ("reversed", "حذف‌شده") if c.status == CashCount.STATUS_REVERSED else ("posted", "ثبت‌شده"),
            "cells": [c.financial_account.name, fa_date(c.count_date), fa_money(c.system_balance_rial, unit),
                      fa_money(c.counted_rial, unit), "—" if diff == 0 else f"{'−' if diff < 0 else '+'}{fa_money(abs(diff), unit)}"],
            "reverse_url": reverse("treasury:cash_count_reverse", args=[c.id])
            if can_reverse and c.status == CashCount.STATUS_POSTED else "",
            "diff": diff,
            "status": c.status,
        })
    return render(request, "treasury/cash_counts.html", {
        "business": business,
        "boxes": boxes,
        "form": form,
        "preview": preview,
        "error_message": error_message,
        "records": records,
        "list_columns": ["صندوق", "تاریخ", "ماندهٔ دفتر", "شمارش واقعی", "اختلاف"],
        "unit_label": "تومان" if unit == "toman" else "ریال",
        "can_post": has_business_permission(request.user, business, PERM_POST_DOCUMENT),
        "section": section("bank"),
    })


@login_required
@require_POST
def cash_count_reverse_view(request: HttpRequest, count_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    count = get_object_or_404(CashCount, pk=count_id, business=business)
    try:
        reverse_cash_count(count=count, actor=request.user, ip_address=extract_client_ip(request))
        messages.success(request, "شمارش و سند اختلاف آن حذف شد.")
    except (ValueError, ValidationError) as exc:
        messages.error(request, form_error_message(exc))
    return redirect("treasury:cash_count_list")


@login_required
@require_GET
def petty_cash_report_view(request: HttpRequest) -> HttpResponse:
    """«تنخواه‌ها»: each petty-cash box with what was given to it, what it spent (by expense account)."""
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="FinancialAccount",
                                ip_address=extract_client_ip(request))
    unit = business.display_currency
    fy = FiscalYear.objects.filter(business=business, start_date__lte=today_tehran(), end_date__gte=today_tehran()).first()
    date_from = fy.start_date if fy else None
    raw_from = (request.GET.get("date_from") or "").strip()
    raw_to = (request.GET.get("date_to") or "").strip()
    error_message = ""
    date_to = today_tehran()
    try:
        if raw_from:
            date_from = parse_form_date(raw_from, label="از تاریخ")
        if raw_to:
            date_to = parse_form_date(raw_to, label="تا تاریخ")
    except ValidationError as exc:
        error_message = form_error_message(exc)
    boxes = FinancialAccount.objects.filter(business=business, is_petty_cash=True).order_by("name")
    cards = []
    for fa in boxes:
        mv = CashMovement.objects.filter(business=business, financial_account=fa, bucket=CashMovement.BUCKET_SETTLED,
                                         effective_date__lte=date_to)
        if date_from:
            mv_period = mv.filter(effective_date__gte=date_from)
        else:
            mv_period = mv
        charged = int(mv_period.filter(direction=CashMovement.DIR_IN).aggregate(s=Sum("amount_rial"))["s"] or 0)
        spent = int(mv_period.filter(direction=CashMovement.DIR_OUT).aggregate(s=Sum("amount_rial"))["s"] or 0)
        balance = int(mv.filter(direction=CashMovement.DIR_IN).aggregate(s=Sum("amount_rial"))["s"] or 0) - int(
            mv.filter(direction=CashMovement.DIR_OUT).aggregate(s=Sum("amount_rial"))["s"] or 0
        )
        expenses = (
            CashTransaction.objects.filter(
                business=business, financial_account=fa, status=CashTransaction.STATUS_POSTED,
                tx_type=CashTransaction.TX_EXPENSE_CASH, effective_date__lte=date_to,
                **({"effective_date__gte": date_from} if date_from else {}),
            )
            .values("contra_account__name")
            .annotate(total=Sum("amount_rial"))
            .order_by("-total")
        )
        cards.append({
            "fa": fa,
            "charged": fa_money(charged, unit),
            "spent": fa_money(spent, unit),
            "balance": fa_money(balance, unit),
            "negative": balance < 0,
            "expenses": [(row["contra_account__name"], fa_money(int(row["total"] or 0), unit)) for row in expenses],
            "turnover_url": reverse("treasury:account_turnover", args=[fa.id]),
            "charge_url": reverse("treasury:tx_create") + f"?tx_type=transfer&destination_financial_account_id={fa.id}",
            "expense_url": reverse("treasury:tx_create") + f"?tx_type=expense_cash&financial_account_id={fa.id}",
        })
    return render(request, "treasury/petty_cash.html", {
        "business": business,
        "cards": cards,
        "date_from": format_jalali(date_from, persian_digits=True) if date_from else "",
        "date_to": format_jalali(date_to, persian_digits=True),
        "error_message": error_message,
        "can_post": has_business_permission(request.user, business, PERM_POST_DOCUMENT),
        "section": section("bank"),
    })

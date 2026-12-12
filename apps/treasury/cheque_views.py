"""Batch 5-B: «چک‌ها» pages — list, register (with a review step), detail with status changes,
settlement against invoices, and «حذف آخرین تغییر». Postings go through apps.treasury.cheques."""
from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q, Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.commerce.models import Party
from apps.commerce.previews import amount_input_text, money_text, party_balance_text
from apps.core.context_processors import get_request_business
from apps.core.form_inputs import FormInputError, form_error_message, parse_form_amount, parse_form_date
from apps.core.listing import chips, fa_date, fa_money, fa_number, section
from apps.core.member_limits import filter_financial_accounts
from apps.core.permissions import PERM_POST_DOCUMENT, PERM_REVERSE_DOCUMENT, PERM_VIEW_REPORTS
from apps.core.services import extract_client_ip, has_business_permission, require_business_permission
from apps.core.types import amount_in_words, format_jalali, normalize_digits, today_tehran
from apps.treasury.allocations import list_party_open_targets
from apps.treasury.cheques import (
    ACTION_LABELS,
    allowed_actions,
    change_cheque_status,
    cheque_source_capacity,
    cheque_title,
    register_cheque,
    undo_last_cheque_event,
)
from apps.treasury.models import Allocation, Cheque, ChequeEvent, FinancialAccount
from apps.treasury.services import allocate_amount

C = Cheque

STATUS_TONE = {
    C.ST_IN_HAND: "draft",
    C.ST_ISSUED: "draft",
    C.ST_CLEARED: "posted",
    C.ST_PASSED: "posted",
    C.ST_ENDORSED: "internal",
    C.ST_RETURNED: "reversed-like",
    C.ST_BOUNCED: "negative",
    C.ST_DELETED: "reversed",
}
STATUS_FILTERS = [
    ("", "همه"),
    ("pending", "در جریان"),
    ("done", "وصول یا پاس‌شده"),
    ("endorsed", "خرج‌شده"),
    ("bounced", "برگشتی"),
    ("deleted", "حذف‌شده"),
]
STATUS_FILTER_MAP = {
    "pending": (C.ST_IN_HAND, C.ST_ISSUED),
    "done": (C.ST_CLEARED, C.ST_PASSED),
    "endorsed": (C.ST_ENDORSED,),
    "bounced": (C.ST_BOUNCED, C.ST_RETURNED),
    "deleted": (C.ST_DELETED,),
}


def _business_or_redirect(request):
    business, _ = get_request_business(request)
    return business


def _badge(ch: Cheque) -> tuple[str, str]:
    return (STATUS_TONE.get(ch.status, "draft"), ch.get_status_display())


def _unit_label(unit: str) -> str:
    return "تومان" if unit == "toman" else "ریال"


@login_required
@require_GET
def cheque_list_view(request: HttpRequest) -> HttpResponse:
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="Cheque",
                                ip_address=extract_client_ip(request))
    kind = request.GET.get("kind", "")
    if kind not in (C.KIND_RECEIVED, C.KIND_ISSUED):
        kind = ""
    state = request.GET.get("state", "")
    if state not in STATUS_FILTER_MAP:
        state = ""
    query = (request.GET.get("q") or "").strip()[:100]
    qs = Cheque.objects.filter(business=business).select_related("party", "endorsee", "financial_account")
    if kind:
        qs = qs.filter(kind=kind)
    if state:
        qs = qs.filter(status__in=STATUS_FILTER_MAP[state])
    else:
        qs = qs.exclude(status=C.ST_DELETED)
    if query:
        digits = normalize_digits(query)
        qs = qs.filter(Q(party__name__icontains=query) | Q(serial__icontains=digits) | Q(sayad_id__icontains=digits)
                       | Q(bank_name__icontains=query))
    from django.db.models import F

    from apps.core.listing import paginate_list, parse_sort, persian_letters_expr

    # List-print fix: person-first rows + explicit sort. Default: due date
    # (nearest first), unchanged from before.
    cheque_sorts = {
        "due_asc": ("سررسید (نزدیک‌ترین اول)", ("due_date", "id")),
        "due_desc": ("سررسید (دورترین اول)", ("-due_date", "-id")),
        "name": ("نام شخص (الفبا)", (persian_letters_expr("party__name"), "serial", "id")),
        "name_desc": ("نام شخص (عکس الفبا)", (persian_letters_expr("party__name").desc(), F("serial").desc(), "-id")),
        "number": ("شمارهٔ چک (صعودی)", ("serial", "id")),
        "number_desc": ("شمارهٔ چک (نزولی)", ("-serial", "-id")),
        "amount_desc": ("مبلغ (بیشترین اول)", ("-amount_rial", "serial", "id")),
        "amount_asc": ("مبلغ (کمترین اول)", ("amount_rial", "serial", "id")),
    }
    sort_key, (_sort_label, sort_order) = parse_sort(request, cheque_sorts, "due_asc")
    page_obj, pagination = paginate_list(request, qs.order_by(*sort_order))
    cheques = list(page_obj.object_list)
    unit = business.display_currency
    today = today_tehran()
    records = []
    for ch in cheques:
        overdue = ch.status in (C.ST_IN_HAND, C.ST_ISSUED) and ch.due_date < today
        who = ch.party.name + (f" ← {ch.endorsee.name}" if ch.endorsee_id and ch.status == C.ST_ENDORSED else "")
        due_text = "سررسید " + fa_date(ch.due_date) + (" (گذشته)" if overdue else "")
        records.append({
            # List-print fix: the person is the row identity; kind + serial
            # + bank + due date is the muted second line. cheque_title()
            # itself is untouched (protected cheques.py).
            "title": who,
            "url": reverse("treasury:cheque_detail", args=[ch.id]),
            "meta": " · ".join(x for x in (f"{ch.get_kind_display()} {fa_number(ch.serial)}", ch.bank_name, due_text) if x),
            "date": "",
            "amount": fa_money(ch.amount_rial, unit),
            "badge": _badge(ch),
            "cells": [who, fa_number(ch.serial), ch.get_kind_display(), ch.bank_name or "—",
                      fa_date(ch.due_date) + (" (گذشته)" if overdue else ""), fa_money(ch.amount_rial, unit)],
            "links": [("چاپ", reverse("treasury:cheque_print", args=[ch.id]))],
        })
    pending = Cheque.objects.filter(business=business, status__in=(C.ST_IN_HAND, C.ST_ISSUED))
    totals = {
        "in_hand": int(pending.filter(kind=C.KIND_RECEIVED).aggregate(s=Sum("amount_rial"))["s"] or 0),
        "issued": int(pending.filter(kind=C.KIND_ISSUED).aggregate(s=Sum("amount_rial"))["s"] or 0),
    }
    base = reverse("treasury:cheque_list")
    return render(request, "treasury/cheques.html", {
        "business": business,
        "records": records,
        "query": query,
        "kind_chips": chips(base, "kind", [("", "همهٔ چک‌ها"), (C.KIND_RECEIVED, "دریافتی"), (C.KIND_ISSUED, "پرداختی")],
                            kind, keep={"state": state, "q": query, "sort": sort_key}),
        "state_chips": chips(base, "state", STATUS_FILTERS, state, keep={"kind": kind, "q": query, "sort": sort_key}),
        "filter_hidden": [("kind", kind), ("state", state)],
        "pagination": pagination,
        "totals_text": {k: fa_money(v, unit) for k, v in totals.items()},
        "list_columns": ["شخص", "شمارهٔ چک", "نوع", "بانک", "سررسید", "مبلغ"],
        "sort_options": [(key, label) for key, (label, _order) in cheque_sorts.items()],
        "sort_current": sort_key,
        "section": section("bank"),
    })


def _form_values(request, kind: str) -> dict[str, str]:
    data = request.POST if request.method == "POST" else request.GET
    return {
        "kind": kind,
        "party_id": data.get("party_id", data.get("party", "")),
        "amount": data.get("amount", ""),
        "serial": data.get("serial", ""),
        "sayad_id": data.get("sayad_id", ""),
        "bank_name": data.get("bank_name", ""),
        "due_date_jalali": data.get("due_date_jalali", ""),
        "effective_date_jalali": data.get("effective_date_jalali", format_jalali(today_tehran(), persian_digits=True)),
        "financial_account_id": data.get("financial_account_id", ""),
        "description": data.get("description", ""),
        "idempotency_key": data.get("idempotency_key", str(uuid.uuid4())),
    }


def _params(business, fv: dict[str, str]) -> dict:
    unit = business.display_currency
    amount = parse_form_amount(fv["amount"], unit, label="مبلغ چک")
    if amount <= 0:
        raise FormInputError("مبلغ چک را بنویسید.")
    if not str(fv["party_id"]).isdigit():
        raise FormInputError("شخص را انتخاب کنید.")
    if not (fv["due_date_jalali"] or "").strip():
        raise FormInputError("تاریخ سررسید را بنویسید.")
    fa = None
    if fv["kind"] == C.KIND_ISSUED:
        if not str(fv["financial_account_id"]).isdigit():
            raise FormInputError("حساب بانکی صاحب دسته‌چک را انتخاب کنید.")
        fa = int(fv["financial_account_id"])
    return {
        "kind": fv["kind"],
        "party": int(fv["party_id"]),
        "amount_rial": amount,
        "serial": fv["serial"],
        "sayad_id": fv["sayad_id"],
        "bank_name": fv["bank_name"],
        "due_date": parse_form_date(fv["due_date_jalali"], label="تاریخ سررسید"),
        "effective_date": parse_form_date(fv["effective_date_jalali"]),
        "financial_account": fa,
        "description": fv["description"],
    }


@login_required
@require_http_methods(["GET", "POST"])
def cheque_create_view(request: HttpRequest) -> HttpResponse:
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    ip_addr = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="Cheque", ip_address=ip_addr)
    kind = (request.POST.get("kind") if request.method == "POST" else request.GET.get("kind")) or C.KIND_RECEIVED
    if kind not in (C.KIND_RECEIVED, C.KIND_ISSUED):
        kind = C.KIND_RECEIVED
    fv = _form_values(request, kind)
    unit = business.display_currency
    sec = section("bank")
    title = "دریافت چک" if kind == C.KIND_RECEIVED else "صدور چک"
    error_message = ""
    if request.method == "POST":
        action = request.POST.get("action", "review")
        try:
            params = _params(business, fv)
            if action == "post":
                cheque = register_cheque(
                    business=business, **params, idempotency_key=fv["idempotency_key"], actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"{cheque_title(cheque)} ثبت شد.")
                return redirect("treasury:cheque_detail", cheque_id=cheque.pk)
            if action == "review":
                party = Party.objects.filter(business=business, pk=params["party"]).first()
                if party is None:
                    raise FormInputError("شخص را انتخاب کنید.")
                fa = FinancialAccount.objects.filter(business=business, pk=params["financial_account"]).first() \
                    if params["financial_account"] else None
                return render(request, "treasury/cheque_review.html", {
                    "business": business, "form_values": fv, "section": sec, "title": title, "party": party,
                    "fa": fa, "params": params,
                    "amount_text": money_text(params["amount_rial"], unit),
                    "amount_words": amount_in_words(params["amount_rial"], unit),
                    "party_balance": party_balance_text(business, party.id, unit),
                    "due_text": fa_date(params["due_date"]),
                    "date_text": fa_date(params["effective_date"]),
                })
            if action == "preview_print":
                # UI redesign phase 2 (§4.2): «چاپ پیش‌نمایش» on the form —
                # the filled form as a pre-document (A5 landscape, like
                # the cheque print), before anything is saved. Same
                # lookups as the review step; an invalid/empty form
                # re-renders with an error instead of printing anything
                # (never a blank form).
                party = Party.objects.filter(business=business, pk=params["party"]).first()
                if party is None:
                    raise FormInputError("شخص را انتخاب کنید.")
                fa = FinancialAccount.objects.filter(business=business, pk=params["financial_account"]).first() \
                    if params["financial_account"] else None
                return render(request, "treasury/cheque_preview_print.html", {
                    "business": business, "form_values": fv, "section": sec, "title": title, "party": party,
                    "fa": fa, "params": params,
                    "amount_text": money_text(params["amount_rial"], unit),
                    "amount_words": amount_in_words(params["amount_rial"], unit),
                    "party_balance": party_balance_text(business, party.id, unit),
                    "due_text": fa_date(params["due_date"]),
                    "date_text": fa_date(params["effective_date"]),
                    "page_size": "A5 landscape",
                    "doc_title": f"پیش‌نمایش چک {'دریافتی' if kind == C.KIND_RECEIVED else 'صدوری'}",
                    "doc_date": params["effective_date"],
                })
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)
    selected_party = None
    if str(fv["party_id"]).isdigit():
        selected_party = Party.objects.filter(business=business, pk=int(fv["party_id"])).first()
    banks = filter_financial_accounts(
        FinancialAccount.objects.filter(business=business, is_active=True, account_type=FinancialAccount.TYPE_BANK),
        request.user, business,
    ).order_by("name")
    return render(request, "treasury/cheque_form.html", {
        "business": business,
        "form_values": fv,
        "section": sec,
        "title": title,
        "unit_label": _unit_label(unit),
        "error_message": error_message,
        "selected_party": selected_party,
        "bank_accounts": banks,
    })


def _event_rows(ch: Cheque, unit: str) -> list[dict]:
    rows = []
    for ev in ch.events.select_related("financial_account", "ar_party", "ap_party", "journal_entry").order_by("id"):
        extra = ""
        if ev.financial_account_id and ev.event_type == ChequeEvent.EV_CLEAR:
            extra = ev.financial_account.name
        elif ev.event_type == ChequeEvent.EV_ENDORSE and ev.ap_party_id:
            extra = "به " + ev.ap_party.name
        rows.append({
            "label": ev.get_event_type_display(),
            "date": fa_date(ev.effective_date),
            "extra": extra,
            "reversed": ev.status == ChequeEvent.STATUS_REVERSED,
            "reversal_date": fa_date(ev.reversal_date) if ev.reversal_date else "",
            "entry": ev.journal_entry,
            "description": ev.description,
        })
    return rows


def _settlement_context(business, ch: Cheque, request) -> dict:
    from apps.treasury.views import allocation_rows, allocation_targets

    unit = business.display_currency
    can_post = has_business_permission(request.user, business, PERM_POST_DOCUMENT)
    blocks = []
    for source_type, title in ((Allocation.SOURCE_CHEQUE_IN, "تسویه با فاکتورهای فروش"),
                               (Allocation.SOURCE_CHEQUE_OUT, "تسویه با فاکتورهای خرید")):
        if source_type == Allocation.SOURCE_CHEQUE_IN and ch.kind != C.KIND_RECEIVED:
            continue
        if source_type == Allocation.SOURCE_CHEQUE_OUT and ch.kind == C.KIND_RECEIVED and not ch.endorsee_id:
            continue
        allocs = list(Allocation.objects.filter(business=business, source_type=source_type, source_id=ch.id).order_by("id"))
        try:
            cap, party, side = cheque_source_capacity(business, source_type, ch.id)
        except ValidationError:
            cap, party, side = 0, None, ""
        targets = []
        if cap > 0 and party is not None:
            targets = [(t["target_type"], t["target_id"], t["label"], t["open_balance"])
                       for t in list_party_open_targets(business, party, side)]
        if not allocs and cap <= 0:
            continue
        blocks.append({
            "title": title + (f" ({party.name})" if party is not None and party.id != ch.party_id else ""),
            "rows": allocation_rows(allocs, unit, can_release=can_post),
            "remaining": cap,
            "remaining_text": amount_input_text(cap, unit) if cap else "",
            "targets": allocation_targets(targets, unit),
            "action_url": reverse("treasury:cheque_allocate", args=[ch.id]) + f"?source={source_type}",
        })
    return {"settlement_blocks": blocks}


@login_required
@require_GET
def cheque_detail_view(request: HttpRequest, cheque_id: int) -> HttpResponse:
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="Cheque",
                                resource_id=str(cheque_id), ip_address=extract_client_ip(request))
    ch = get_object_or_404(Cheque.objects.select_related("party", "endorsee", "financial_account"), pk=cheque_id,
                           business=business)
    unit = business.display_currency
    actions = allowed_actions(ch) if has_business_permission(request.user, business, PERM_POST_DOCUMENT) else []
    accounts = filter_financial_accounts(
        FinancialAccount.objects.filter(business=business, is_active=True), request.user, business
    ).order_by("account_type", "name")
    last_event = ch.events.filter(status=ChequeEvent.STATUS_POSTED).order_by("-id").first()
    ctx = {
        "business": business,
        "cheque": ch,
        "title": cheque_title(ch),
        "badge": _badge(ch),
        "section": section("bank"),
        "amount_words": amount_in_words(ch.amount_rial, unit),
        "events": _event_rows(ch, unit),
        "actions": [(a, ACTION_LABELS[a]) for a in actions],
        "accounts": accounts,
        "bank_accounts": [a for a in accounts if a.account_type == FinancialAccount.TYPE_BANK],
        "today": format_jalali(today_tehran(), persian_digits=True),
        "can_undo": last_event is not None and has_business_permission(request.user, business, PERM_REVERSE_DOCUMENT),
        "undo_label": ("حذف این چک" if last_event and last_event.event_type in (ChequeEvent.EV_RECEIVE, ChequeEvent.EV_ISSUE)
                       else f"حذف آخرین تغییر ({last_event.get_event_type_display()})" if last_event else ""),
        "undo_date": format_jalali(today_tehran(), persian_digits=True),
        "unit_label": _unit_label(unit),
        "overdue": ch.status in (C.ST_IN_HAND, C.ST_ISSUED) and ch.due_date < today_tehran(),
    }
    ctx.update(_settlement_context(business, ch, request))
    return render(request, "treasury/cheque_detail.html", ctx)


@login_required
@require_GET
def cheque_print_view(request: HttpRequest, cheque_id: int) -> HttpResponse:
    """Phase 2: standalone A5-landscape print of one cheque with its
    history (UI redesign phase 2, audit §4.2: cheques print A5 landscape)."""
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="Cheque",
                                resource_id=str(cheque_id), ip_address=extract_client_ip(request))
    ch = get_object_or_404(Cheque.objects.select_related("party", "endorsee", "financial_account"), pk=cheque_id,
                           business=business)
    unit = business.display_currency
    return render(
        request,
        "treasury/cheque_print.html",
        {
            "business": business,
            "cheque": ch,
            "amount_words": amount_in_words(ch.amount_rial, unit),
            "events": _event_rows(ch, unit),
            "overdue": ch.status in (C.ST_IN_HAND, C.ST_ISSUED) and ch.due_date < today_tehran(),
            "doc_title": cheque_title(ch),
            "doc_date": ch.issue_date,
            "page_size": "A5 landscape",
            "section_dark": section("bank").get("dark", "#4F46E5"),
            "back_url": reverse("treasury:cheque_detail", args=[ch.id]),
        },
    )


@login_required
@require_POST
def cheque_action_view(request: HttpRequest, cheque_id: int) -> HttpResponse:
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    ch = get_object_or_404(Cheque, pk=cheque_id, business=business)
    try:
        change_cheque_status(
            cheque=ch,
            action=request.POST.get("action", ""),
            effective_date=parse_form_date(request.POST.get("effective_date_jalali")),
            financial_account=request.POST.get("financial_account_id") or None,
            endorsee=request.POST.get("party_id") or None,
            description=request.POST.get("description", ""),
            confirm_warnings=request.POST.get("confirm_warnings") in ("on", "true", "1"),
            actor=request.user,
            ip_address=extract_client_ip(request),
        )
        ch.refresh_from_db()
        messages.success(request, f"وضعیت چک «{ch.get_status_display()}» شد.")
    except (ValueError, TypeError, ValidationError) as exc:
        messages.error(request, form_error_message(exc))
    return redirect("treasury:cheque_detail", cheque_id=ch.pk)


@login_required
@require_POST
def cheque_undo_view(request: HttpRequest, cheque_id: int) -> HttpResponse:
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    ch = get_object_or_404(Cheque, pk=cheque_id, business=business)
    try:
        undo_last_cheque_event(
            cheque=ch,
            effective_date=parse_form_date(request.POST.get("effective_date_jalali")),
            reason=request.POST.get("reason", ""),
            confirm_warnings=request.POST.get("confirm_warnings") in ("on", "true", "1"),
            actor=request.user,
            ip_address=extract_client_ip(request),
        )
        ch.refresh_from_db()
        messages.success(request, "چک حذف شد." if ch.status == C.ST_DELETED else f"آخرین تغییر حذف شد؛ وضعیت: {ch.get_status_display()}.")
    except (ValueError, TypeError, ValidationError) as exc:
        messages.error(request, form_error_message(exc))
    return redirect("treasury:cheque_detail", cheque_id=ch.pk)


@login_required
@require_POST
def cheque_allocate_view(request: HttpRequest, cheque_id: int) -> HttpResponse:
    business = _business_or_redirect(request)
    if business is None:
        return redirect("core:business_select")
    ch = get_object_or_404(Cheque, pk=cheque_id, business=business)
    source_type = request.GET.get("source") or request.POST.get("source") or Allocation.SOURCE_CHEQUE_IN
    if source_type not in (Allocation.SOURCE_CHEQUE_IN, Allocation.SOURCE_CHEQUE_OUT):
        source_type = Allocation.SOURCE_CHEQUE_IN
    try:
        spec = request.POST.get("target_spec", "")
        if ":" not in spec:
            raise ValidationError("مقصد تسویه نامعتبر است.")
        target_type, target_id = spec.split(":", 1)
        allocate_amount(
            business=business,
            source_type=source_type,
            source_id=ch.id,
            target_type=target_type,
            target_id=int(target_id),
            amount_rial=parse_form_amount(request.POST.get("amount"), business.display_currency, label="مبلغ تسویه"),
            actor=request.user,
            ip_address=extract_client_ip(request),
        )
        messages.success(request, "تسویه ثبت شد.")
    except (ValueError, TypeError, ValidationError) as exc:
        messages.error(request, form_error_message(exc))
    return redirect("treasury:cheque_detail", cheque_id=ch.pk)

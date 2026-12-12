"""Phase 5b: «اصلاح حساب اشخاص» (P-25) pages — list, form with review, detail and reverse.

View layer only: posting and reversing go through the existing post_party_adjustment /
reverse_party_adjustment services.
"""

from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.commerce.models import Party
from apps.commerce.previews import money_text, party_ledger_balance
from apps.core.context_processors import get_request_business
from apps.core.form_inputs import FormInputError, form_error_message, parse_form_amount, parse_form_date
from apps.core.navigation import NAV_SECTIONS
from apps.core.permissions import PERM_MANUAL_JOURNAL, PERM_REVERSE_DOCUMENT
from apps.core.services import extract_client_ip, has_business_permission, require_business_permission
from apps.core.types import to_persian_digits, amount_in_words, format_jalali, today_tehran
from apps.ledger.coa import CONTROL_ACCOUNT_CODES
from apps.ledger.models import Account
from apps.treasury.models import PartyAdjustment
from apps.treasury.services import post_party_adjustment, reverse_party_adjustment

PA = PartyAdjustment
HELP_TEXT = "برای سوخت مطالبات، جریمهٔ دیرکرد، تخفیف بعد از فروش یا تهاتر استفاده می‌شود."
EFFECT_DEBIT = "debit"
EFFECT_CREDIT = "credit"
EFFECT_LABELS = {
    EFFECT_DEBIT: "بدهکار شود (بدهی او بیشتر شود)",
    EFFECT_CREDIT: "بستانکار شود (بدهی او کمتر شود)",
}
DIRECTION_LABELS = {
    (PA.ACCOUNT_AR, PA.DIR_INCREASE): EFFECT_LABELS[EFFECT_DEBIT],
    (PA.ACCOUNT_AP, PA.DIR_DECREASE): EFFECT_LABELS[EFFECT_DEBIT],
    (PA.ACCOUNT_AR, PA.DIR_DECREASE): EFFECT_LABELS[EFFECT_CREDIT],
    (PA.ACCOUNT_AP, PA.DIR_INCREASE): EFFECT_LABELS[EFFECT_CREDIT],
}


def route_effect(party, effect: str, balance: int) -> tuple[str, str]:
    """Section 12-3: the user only says «بدهکار/بستانکار»; the system picks 1104 or 2101.

    The side that already carries the person's balance absorbs a reducing adjustment;
    otherwise a debit goes to 1104 (claim) and a credit to 2101 (debt). The walk-in
    customer only ever uses 1104.
    """
    if effect == EFFECT_DEBIT:
        if balance < 0 and not party.is_system:
            return PA.ACCOUNT_AP, PA.DIR_DECREASE
        return PA.ACCOUNT_AR, PA.DIR_INCREASE
    if balance > 0 or party.is_system:
        return PA.ACCOUNT_AR, PA.DIR_DECREASE
    return PA.ACCOUNT_AP, PA.DIR_INCREASE


def _section() -> dict:
    return next(sec for sec in NAV_SECTIONS if sec["id"] == "people")


def _contra_accounts(business):
    return (
        Account.objects.filter(business=business, is_active=True, is_postable=True)
        .exclude(code__in=CONTROL_ACCOUNT_CODES)
        .exclude(control_dimension_type__in=(Account.DIM_PARTY, Account.DIM_ITEM))  # 1109 / 2106 (batch 5-B)
        .exclude(code="3104")
        .order_by("code")
    )


def _balance_line(balance: int, unit: str) -> str:
    if balance == 0:
        return "تسویه"
    return f"{money_text(abs(balance), unit)} {'بدهکار' if balance > 0 else 'بستانکار'}"


def _balance_effect(account_code: str, direction: str, amount: int) -> int:
    """Change of (debit − credit) on the party's 1104/2101 lines, as posted by the service."""
    party_is_debit = (account_code == PA.ACCOUNT_AR and direction == PA.DIR_INCREASE) or (
        account_code == PA.ACCOUNT_AP and direction == PA.DIR_DECREASE
    )
    return amount if party_is_debit else -amount


@login_required
@require_GET
def party_adjustment_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(
        request.user, business, PERM_MANUAL_JOURNAL, resource_type="PartyAdjustment", ip_address=extract_client_ip(request)
    )
    from apps.core.listing import paginate_list

    adjustments_qs = (
        PA.objects.filter(business=business).select_related("party", "contra_account").order_by("-effective_date", "-id")
    )
    adjustments, pagination = paginate_list(request, adjustments_qs)
    return render(
        request,
        "treasury/party_adjustments.html",
        {"business": business, "adjustments": adjustments, "pagination": pagination, "section": _section(), "help_text": HELP_TEXT, "labels": DIRECTION_LABELS},
    )


@login_required
@require_http_methods(["GET", "POST"])
def party_adjustment_create_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    ip_addr = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_MANUAL_JOURNAL, resource_type="PartyAdjustment", ip_address=ip_addr)
    unit = business.display_currency
    data = request.POST if request.method == "POST" else request.GET
    fv = {
        "party_id": data.get("party_id", ""),
        "effect": data.get("effect", ""),
        "account_code": data.get("account_code", PA.ACCOUNT_AR),
        "direction": data.get("direction", PA.DIR_DECREASE),
        "amount": data.get("amount", ""),
        "contra_account_code": data.get("contra_account_code", ""),
        "effective_date_jalali": data.get("effective_date_jalali", format_jalali(today_tehran(), persian_digits=True)),
        "description": data.get("description", ""),
        "idempotency_key": data.get("idempotency_key", str(uuid.uuid4())),
    }
    error_message = ""
    party = None
    if fv["party_id"].strip().isdigit():
        party = Party.objects.filter(business=business, pk=int(fv["party_id"]), is_active=True).first()

    if request.method == "POST":
        action = request.POST.get("action", "review")
        try:
            if party is None:
                raise FormInputError("شخص را انتخاب کنید.")
            if fv["effect"] in (EFFECT_DEBIT, EFFECT_CREDIT):
                fv["account_code"], fv["direction"] = route_effect(
                    party, fv["effect"], party_ledger_balance(business, party.id)
                )
            if fv["account_code"] not in (PA.ACCOUNT_AR, PA.ACCOUNT_AP):
                raise FormInputError("نوع اصلاح را انتخاب کنید.")
            if fv["direction"] not in (PA.DIR_INCREASE, PA.DIR_DECREASE):
                raise FormInputError("نوع اصلاح را انتخاب کنید.")
            amount = parse_form_amount(fv["amount"], unit, label="مبلغ")
            if amount <= 0:
                raise FormInputError("مبلغ را وارد کنید.")
            contra = _contra_accounts(business).filter(code=fv["contra_account_code"]).first()
            if contra is None:
                raise FormInputError("حساب مقابل را از فهرست انتخاب کنید.")
            eff_date = parse_form_date(fv["effective_date_jalali"])
            if action == "post":
                adj = post_party_adjustment(
                    business=business,
                    effective_date=eff_date,
                    party=party,
                    direction=fv["direction"],
                    contra_account=contra,
                    amount_rial=amount,
                    account_code=fv["account_code"],
                    description=fv["description"],
                    idempotency_key=fv["idempotency_key"],
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"اصلاح حساب شمارهٔ {to_persian_digits(adj.number)} ثبت قطعی شد.")
                return redirect("treasury:party_adjustment_detail", adj_id=adj.pk)
            if action == "review":
                before = party_ledger_balance(business, party.id)
                after = before + _balance_effect(fv["account_code"], fv["direction"], amount)
                return render(
                    request,
                    "treasury/party_adjustment_review.html",
                    {
                        "business": business,
                        "form_values": fv,
                        "section": _section(),
                        "party": party,
                        "contra": contra,
                        "effective_date": eff_date,
                        "direction_label": DIRECTION_LABELS[(fv["account_code"], fv["direction"])],
                        "amount_text": money_text(amount, unit),
                        "amount_words": amount_in_words(amount, unit),
                        "balance_before": _balance_line(before, unit),
                        "balance_after": _balance_line(after, unit),
                    },
                )
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    return render(
        request,
        "treasury/party_adjustment_form.html",
        {
            "business": business,
            "form_values": fv,
            "section": _section(),
            "help_text": HELP_TEXT,
            "selected_party": party,
            "contra_accounts": _contra_accounts(business),
            "unit_label": "تومان" if unit == "toman" else "ریال",
            "error_message": error_message,
        },
    )


@login_required
@require_GET
def party_adjustment_detail_view(request: HttpRequest, adj_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(
        request.user, business, PERM_MANUAL_JOURNAL, resource_type="PartyAdjustment", resource_id=str(adj_id), ip_address=extract_client_ip(request)
    )
    adj = get_object_or_404(PA.objects.select_related("party", "contra_account", "journal_entry"), pk=adj_id, business=business)
    return render(
        request,
        "treasury/party_adjustment_detail.html",
        {
            "business": business,
            "adj": adj,
            "section": _section(),
            "direction_label": DIRECTION_LABELS.get((adj.account_code, adj.direction), adj.get_direction_display()),
            "can_reverse": adj.status == PA.STATUS_POSTED and has_business_permission(request.user, business, PERM_REVERSE_DOCUMENT),
            "default_date": format_jalali(adj.effective_date, persian_digits=True),
        },
    )


@login_required
@require_POST
def party_adjustment_reverse_view(request: HttpRequest, adj_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    adj = get_object_or_404(PA, pk=adj_id, business=business)
    try:
        # Batch 3 «حذف»: its settlements are freed first (auto-settlement moves them afterwards).
        from django.db import transaction
        from django.db.models import Q

        from apps.treasury.models import Allocation
        from apps.treasury.services import release_allocation

        with transaction.atomic():
            for al in Allocation.objects.filter(business=business, status=Allocation.STATUS_ACTIVE).filter(
                Q(source_type=Allocation.SOURCE_PARTY_ADJUSTMENT, source_id=adj.id)
                | Q(target_type=Allocation.TARGET_PARTY_ADJUSTMENT, target_id=adj.id)
            ).order_by("id"):
                release_allocation(allocation=al, reason="حذف توسط کاربر", actor=request.user, ip_address=extract_client_ip(request))
            _reverse_adjustment(request, adj)
        messages.success(request, "اصلاح حساب حذف شد.")
    except (ValueError, TypeError, ValidationError) as exc:
        messages.error(request, form_error_message(exc))
    return redirect("treasury:party_adjustment_detail", adj_id=adj.pk)


def _reverse_adjustment(request: HttpRequest, adj) -> None:
    reverse_party_adjustment(
        adjustment=adj,
        effective_date=parse_form_date(request.POST.get("effective_date_jalali"), label="تاریخ"),
        reason=request.POST.get("reason", ""),
        actor=request.user,
        ip_address=extract_client_ip(request),
    )

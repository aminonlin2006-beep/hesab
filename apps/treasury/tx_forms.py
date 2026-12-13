"""Phase 5b: redesigned «دریافت و پرداخت» forms (one page per menu item) with a review step.

Only the view layer: every posting goes through the existing preflight_cash_transaction
and post_cash_transaction services; amounts are typed in the display unit.
"""

from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from apps.commerce.editing import cash_tx_edit_block_reason, cash_tx_form_prefill, replace_cash_tx
from apps.commerce.models import Party
from apps.commerce.previews import money_text, party_balance_text
from apps.core.context_processors import get_request_business
from apps.core.form_inputs import FormInputError, form_error_message, parse_form_amount, parse_form_date
from apps.core.navigation import NAV_SECTIONS
from apps.core.permissions import PERM_MANUAL_JOURNAL, PERM_OWNER_EQUITY, PERM_POST_DOCUMENT
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import to_persian_digits, amount_in_words, format_jalali, today_tehran
from apps.ledger.coa import CLOSING_ONLY_ACCOUNT_CODES, CONTROL_ACCOUNT_CODES
from apps.ledger.models import Account
from apps.treasury.models import CashMovement, CashTransaction, FinancialAccount
from apps.treasury.services import get_financial_account_balance, post_cash_transaction, preflight_cash_transaction

T = CashTransaction

# One form per menu item; a group with two types shows a two-way switch.
GROUPS: dict[str, dict] = {
    "receipt": {"title": "دریافت", "types": [(T.TX_RECEIPT, "دریافت")], "section": "treasury"},
    "payment": {"title": "پرداخت", "types": [(T.TX_PAYMENT, "پرداخت")], "section": "treasury"},
    "expense": {
        "title": "ثبت هزینه",
        "types": [(T.TX_EXPENSE_CASH, "پرداخت‌شده"), (T.TX_EXPENSE_ACCRUED, "پرداخت‌نشده")],
        "section": "purchase",
    },
    "transfer": {"title": "انتقال وجه", "types": [(T.TX_TRANSFER, "انتقال")], "section": "treasury"},
    "owner": {
        "title": "برداشت و آوردهٔ مالک",
        "types": [(T.TX_OWNER_DRAW, "برداشت مالک"), (T.TX_OWNER_CONTRIBUTION, "آوردهٔ مالک")],
        "section": "treasury",
    },
    "refund": {
        "title": "استرداد وجه",
        "types": [(T.TX_CUSTOMER_REFUND, "به مشتری"), (T.TX_VENDOR_REFUND, "از تأمین‌کننده")],
        "section": "treasury",
    },
    "other_income": {"title": "درآمد متفرقه", "types": [(T.TX_OTHER_INCOME, "درآمد متفرقه")], "section": "treasury"},
    "free": {"title": "سایر دریافت و پرداخت", "types": [(T.TX_FREE_CASH_ENTRY, "سند آزاد")], "section": "treasury"},
    "pos": {"title": "واریز کارت‌خوان", "types": [(T.TX_POS_SETTLEMENT, "واریز")], "section": "bank"},
}
TYPE_TO_GROUP = {tx: key for key, grp in GROUPS.items() for tx, _ in grp["types"]}

PARTY_ROLE = {
    T.TX_RECEIPT: "customer",
    T.TX_PAYMENT: "vendor",
    T.TX_EXPENSE_ACCRUED: "vendor",
    T.TX_CUSTOMER_REFUND: "customer",
    T.TX_VENDOR_REFUND: "vendor",
}
PARTY_REQUIRED = {T.TX_RECEIPT, T.TX_PAYMENT, T.TX_CUSTOMER_REFUND, T.TX_VENDOR_REFUND}
INFLOW = {T.TX_RECEIPT, T.TX_OWNER_CONTRIBUTION, T.TX_VENDOR_REFUND, T.TX_POS_SETTLEMENT, T.TX_OTHER_INCOME}
OUTFLOW = {T.TX_PAYMENT, T.TX_EXPENSE_CASH, T.TX_OWNER_DRAW, T.TX_CUSTOMER_REFUND}
METHODS = ((T.METHOD_CASH, "نقد"), (T.METHOD_POS, "کارت‌خوان"), (T.METHOD_BANK_TRANSFER, "انتقال بانکی"))


def _section(key: str) -> dict:
    return next(sec for sec in NAV_SECTIONS if sec["id"] == key)


def _form_values(request: HttpRequest, tx_type: str) -> dict[str, str]:
    data = request.POST if request.method == "POST" else request.GET
    return {
        "tx_type": tx_type,
        "effective_date_jalali": data.get("effective_date_jalali", format_jalali(today_tehran(), persian_digits=True)),
        "amount": data.get("amount", ""),
        "fee": data.get("fee", ""),
        "method": data.get("method", T.METHOD_CASH),
        "free_direction": data.get("free_direction", T.FREE_OUT),
        "financial_account_id": data.get("financial_account_id", ""),
        "destination_financial_account_id": data.get("destination_financial_account_id", ""),
        "party_id": data.get("party_id", ""),
        "contra_account_code": data.get("contra_account_code", ""),
        "description": data.get("description", ""),
        "idempotency_key": data.get("idempotency_key", str(uuid.uuid4())),
        "replaces_id": request.POST.get("replaces_id", "") if request.method == "POST" else "",
    }


def _int_or_none(raw: str) -> int | None:
    raw = (raw or "").strip()
    return int(raw) if raw.isdigit() else None


def _auto_refund_type(business, tx_type: str, party, amount: int) -> str:
    """Batch 3: «استرداد وجه» is no longer a menu item. Paying a customer who has unused credit is
    a customer refund (P-22); receiving from a supplier we prepaid is a vendor refund (P-23)."""
    from apps.treasury.allocations import get_party_unused_credit_1104, get_party_unused_debit_2101

    if party is None or amount <= 0 or getattr(party, "is_system", False):
        return tx_type
    if tx_type == T.TX_PAYMENT and get_party_unused_credit_1104(business, party) >= amount:
        return T.TX_CUSTOMER_REFUND
    if tx_type == T.TX_RECEIPT and get_party_unused_debit_2101(business, party) >= amount:
        return T.TX_VENDOR_REFUND
    return tx_type


def _service_params(business, fv: dict[str, str], unit: str) -> dict:
    tx_type = fv["tx_type"]
    amount = parse_form_amount(fv["amount"], unit, label="مبلغ")
    if amount <= 0:
        raise FormInputError("مبلغ را وارد کنید.")
    party = _int_or_none(fv["party_id"])
    if tx_type in PARTY_REQUIRED and party is None:
        raise FormInputError("شخص را انتخاب کنید.")
    if tx_type in (T.TX_PAYMENT, T.TX_RECEIPT) and party is not None:
        tx_type = _auto_refund_type(business, tx_type, Party.objects.filter(business=business, pk=party).first(), amount)
    fa = _int_or_none(fv["financial_account_id"])
    if tx_type != T.TX_EXPENSE_ACCRUED and fa is None:
        raise FormInputError("صندوق یا حساب بانکی را انتخاب کنید.")
    method = fv["method"] if fv["method"] in dict(METHODS) else T.METHOD_CASH
    return {
        "tx_type": tx_type,
        "effective_date": parse_form_date(fv["effective_date_jalali"]),
        "amount_rial": amount,
        "fee_rial": parse_form_amount(fv["fee"], unit, label="کارمزد") if tx_type == T.TX_TRANSFER else 0,
        "method": method if tx_type == T.TX_RECEIPT else T.METHOD_CASH,
        "free_direction": fv["free_direction"] if tx_type == T.TX_FREE_CASH_ENTRY else "",
        "financial_account": fa if tx_type != T.TX_EXPENSE_ACCRUED else None,
        "destination_financial_account": _int_or_none(fv["destination_financial_account_id"]) if tx_type == T.TX_TRANSFER else None,
        "party": party if tx_type in PARTY_ROLE else None,
        "contra_account": (fv["contra_account_code"] or None)
        if tx_type in (T.TX_EXPENSE_CASH, T.TX_EXPENSE_ACCRUED, T.TX_FREE_CASH_ENTRY, T.TX_OTHER_INCOME)
        else None,
    }


def _contra_accounts(business, tx_type: str):
    qs = Account.objects.filter(business=business, is_postable=True, is_active=True)
    if tx_type in (T.TX_EXPENSE_CASH, T.TX_EXPENSE_ACCRUED):
        return qs.filter(code__startswith="61").order_by("code")
    if tx_type == T.TX_OTHER_INCOME:
        return qs.filter(code__startswith="42").order_by("code")
    return (
        qs.filter(control_dimension_type=Account.DIM_NONE)
        .exclude(code__in=CONTROL_ACCOUNT_CODES | CLOSING_ONLY_ACCOUNT_CODES)
        .order_by("code")
    )


def _review_context(business, fv, params, unit) -> dict:
    preflight = preflight_cash_transaction(business=business, **params)
    fa = FinancialAccount.objects.filter(business=business, pk=params["financial_account"]).first() if params["financial_account"] else None
    dest = (
        FinancialAccount.objects.filter(business=business, pk=params["destination_financial_account"]).first()
        if params["destination_financial_account"]
        else None
    )
    party = Party.objects.filter(business=business, pk=params["party"]).first() if params["party"] else None
    contra = Account.objects.filter(business=business, code=params["contra_account"]).first() if params["contra_account"] else None
    tx_type = params["tx_type"]
    amount = params["amount_rial"]
    if tx_type == T.TX_FREE_CASH_ENTRY:
        sign = 1 if params["free_direction"] == T.FREE_IN else -1
    else:
        sign = 1 if tx_type in INFLOW else -1 if tx_type in OUTFLOW else 0
    cash_rows = []
    if fa is not None and tx_type != T.TX_TRANSFER and sign:
        in_transit = tx_type == T.TX_RECEIPT and params["method"] == T.METHOD_POS and business.pos_settlement_account_code == business.POS_IN_TRANSIT
        bucket = CashMovement.BUCKET_IN_TRANSIT if in_transit else CashMovement.BUCKET_SETTLED
        before = get_financial_account_balance(fa, bucket=bucket)
        cash_rows.append({"label": ("وجوه در راه " if in_transit else "موجودی ") + fa.name, "before": before, "after": before + sign * amount})
    if tx_type == T.TX_TRANSFER and fa is not None and dest is not None:
        for acc, delta in ((fa, -amount - params["fee_rial"]), (dest, amount)):
            before = get_financial_account_balance(acc)
            cash_rows.append({"label": "موجودی " + acc.name, "before": before, "after": before + delta})
    return {
        "preflight": preflight,
        "fa": fa,
        "dest": dest,
        "party": party,
        "contra": contra,
        "amount_text": money_text(amount, unit),
        "fee_text": money_text(params["fee_rial"], unit) if params["fee_rial"] else "",
        "amount_words": amount_in_words(amount, unit),
        "cash_rows": cash_rows,
        "party_balance": party_balance_text(business, party.id, unit) if party else "",
        "type_label": dict(T.TX_TYPE_CHOICES).get(tx_type, tx_type),
    }


@login_required
@require_http_methods(["GET", "POST"])
def cash_tx_create_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    ip_addr = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="CashTransaction", ip_address=ip_addr)

    data = request.POST if request.method == "POST" else request.GET
    # Section 12-B: «ویرایش» opens this form filled with the document; saving replaces it.
    original = None
    edit_id = request.POST.get("replaces_id") if request.method == "POST" else request.GET.get("edit", "")
    if str(edit_id or "").isdigit():
        original = T.objects.filter(business=business, pk=int(edit_id)).first()
        if original is None or original.tx_type not in TYPE_TO_GROUP:
            return redirect("treasury:tx_list")
        block = cash_tx_edit_block_reason(original)
        if block and request.method == "GET":
            messages.error(request, block)
            return redirect("treasury:tx_detail", tx_id=original.pk)
    # Batch 3: «کپی» / «بازگردانی» open the form filled from another document; saving makes a new one.
    copy_source = None
    if original is None and request.method == "GET" and str(request.GET.get("copy", "")).isdigit():
        copy_source = T.objects.filter(business=business, pk=int(request.GET["copy"])).first()
        if copy_source is not None and copy_source.tx_type not in TYPE_TO_GROUP:
            copy_source = None
    # The prefill below overwrites form_values.tx_type with the edited/copied
    # document's type, so the form will carry — and submit — the source
    # document's type, not the requested one. Resolve that type first:
    # otherwise ?copy=<free-entry>&tx_type=receipt would render the locked
    # free-entry form in simple mode. (CodeRabbit PR #8 finding 1.)
    if request.method == "GET" and (original is not None or copy_source is not None):
        tx_type = original.tx_type if original is not None else copy_source.tx_type
    else:
        tx_type = (
            data.get("tx_type")
            or request.GET.get("tx_type")
            or (original.tx_type if original else "")
            or (copy_source.tx_type if copy_source else "")
            or T.TX_RECEIPT
        )
    if tx_type not in TYPE_TO_GROUP:
        tx_type = T.TX_RECEIPT
    group_key = TYPE_TO_GROUP[tx_type]
    group = GROUPS[group_key]
    extra_perm = {"owner": PERM_OWNER_EQUITY, "free": PERM_MANUAL_JOURNAL}.get(group_key)
    if extra_perm:
        require_business_permission(request.user, business, extra_perm, resource_type="CashTransaction", ip_address=ip_addr)
    section = _section(group["section"])
    unit = business.display_currency
    fv = _form_values(request, tx_type)
    if original is not None:
        if request.method == "GET":
            fv.update(cash_tx_form_prefill(original, unit))
        fv["replaces_id"] = str(original.pk)
    elif copy_source is not None:
        fv.update(cash_tx_form_prefill(copy_source, unit))
        fv["replaces_id"] = ""
        if copy_source.status == T.STATUS_POSTED:
            fv["effective_date_jalali"] = format_jalali(today_tehran(), persian_digits=True)
    error_message = ""

    if request.method == "POST":
        action = request.POST.get("action", "review")
        try:
            params = _service_params(business, fv, unit)
            if action == "post":
                def post_new():
                    return post_cash_transaction(
                        business=business,
                        **params,
                        description=fv["description"],
                        idempotency_key=fv["idempotency_key"],
                        confirm_warnings=request.POST.get("confirm_warnings") in ("true", "on", "1"),
                        actor=request.user,
                        ip_address=ip_addr,
                    )

                if original is not None:
                    done = T.objects.filter(
                        business=business, idempotency_key=fv["idempotency_key"], status=T.STATUS_POSTED
                    ).first()
                    if done is not None:  # the same form sent twice
                        return redirect("treasury:tx_detail", tx_id=done.pk)
                    tx = replace_cash_tx(original=original, post_new=post_new, actor=request.user, ip_address=ip_addr)
                    messages.success(
                        request, f"سند شماره {to_persian_digits(tx.number)} ثبت شد و جای سند شماره {to_persian_digits(original.number)} را گرفت."
                    )
                    return redirect("treasury:tx_detail", tx_id=tx.pk)
                tx = post_new()
                messages.success(request, f"سند دریافت و پرداخت شماره {to_persian_digits(tx.number)} ثبت قطعی شد.")
                return redirect("treasury:tx_detail", tx_id=tx.pk)
            if action == "review":
                ctx = _review_context(business, fv, params, unit)
                ctx.update({"business": business, "form_values": fv, "group": group, "section": section, "unit": unit})
                # Review 2026-12-13 (M-H86): say it before posting when a
                # payment/receipt is turned into a refund by itself.
                if params["tx_type"] == T.TX_CUSTOMER_REFUND and fv["tx_type"] == T.TX_PAYMENT:
                    ctx["routed_note"] = (
                        "این پرداخت «استرداد وجه» ثبت می‌شود: این شخص پیش‌تر بیشتر از بدهی‌اش پرداخت کرده "
                        "و مبلغ از همان طلب او کم می‌شود."
                    )
                elif params["tx_type"] == T.TX_VENDOR_REFUND and fv["tx_type"] == T.TX_RECEIPT:
                    ctx["routed_note"] = (
                        "این دریافت «دریافت استرداد» ثبت می‌شود: پیش‌تر بیشتر از بدهی‌مان به این شخص پرداخته‌ایم "
                        "و مبلغ از همان پیش‌پرداخت کم می‌شود."
                    )
                return render(request, "treasury/tx_review.html", ctx)
            if action == "preview_print":
                # UI redesign phase 2 (§4.2): «چاپ پیش‌نمایش» on the form —
                # the filled form as a pre-document (A5), before anything
                # is saved. Same _review_context as the review step; an
                # invalid/empty form re-renders with an error instead of
                # printing anything (never a blank form).
                ctx = _review_context(business, fv, params, unit)
                ctx.update({
                    "business": business,
                    "form_values": fv,
                    "group": group,
                    "section": section,
                    "unit": unit,
                    "page_size": "A5",
                    "doc_title": f"پیش‌نمایش {ctx['type_label']}",
                    "doc_date": params["effective_date"],
                })
                return render(request, "treasury/tx_preview_print.html", ctx)
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    party_role = PARTY_ROLE.get(tx_type, "")
    selected_party = None
    if _int_or_none(fv["party_id"]):
        selected_party = Party.objects.filter(business=business, pk=int(fv["party_id"])).first()
    from apps.core.member_limits import filter_financial_accounts

    accounts = filter_financial_accounts(
        FinancialAccount.objects.filter(business=business, is_active=True), request.user, business
    ).order_by("account_type", "name")
    dest_accounts = FinancialAccount.objects.filter(business=business, is_active=True).order_by("account_type", "name")
    if tx_type == T.TX_POS_SETTLEMENT:
        accounts = accounts.filter(account_type=FinancialAccount.TYPE_BANK)
    return render(
        request,
        "treasury/tx_form.html",
        {
            "business": business,
            "form_values": fv,
            "group": group,
            "group_key": group_key,
            "section": section,
            "unit": unit,
            "unit_label": "تومان" if unit == "toman" else "ریال",
            "error_message": error_message,
            "financial_accounts": accounts,
            "destination_accounts": dest_accounts,
            "contra_accounts": _contra_accounts(business, tx_type) if group_key in ("expense", "free", "other_income") else [],
            "party_role": party_role,
            "selected_party": selected_party,
            "methods": METHODS,
            "types_party_role": PARTY_ROLE,
            "editing_tx": original,
        },
    )

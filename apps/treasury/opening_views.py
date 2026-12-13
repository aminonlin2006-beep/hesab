"""Opening balance (اطلاعات اول دوره) page: form -> server review -> post (Phase 5b-9).

Posting and reversal use the unchanged post_opening_balance / reverse_opening_balance;
the review uses the read-only preview_opening_balance.
"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.commerce.models import Party
from apps.core.context_processors import get_request_business
from apps.core.form_inputs import (
    FormInputError,
    form_error_message,
    parse_form_amount,
    parse_form_date,
    parse_form_id,
    parse_form_qty,
    row_prefix,
)
from apps.core.navigation import NAV_SECTIONS
from apps.core.permissions import PERM_MANUAL_JOURNAL
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import to_persian_digits, format_jalali, today_tehran
from apps.inventory.models import Item
from apps.ledger.coa import CLOSING_ONLY_ACCOUNT_CODES, CONTROL_ACCOUNT_CODES
from apps.ledger.models import Account, FiscalYear
from apps.reporting.reconciliation import control_reconciliation_report
from apps.treasury.models import FinancialAccount, OpeningBatch, OpeningBatchLine
from apps.treasury.services import (
    OpeningLineInput,
    post_opening_balance,
    preview_opening_balance,
    reverse_opening_balance,
)

KIND_LABELS = {
    OpeningBatchLine.KIND_CASH_BANK: "صندوق / بانک",
    OpeningBatchLine.KIND_PARTY: "شخص",
    OpeningBatchLine.KIND_INVENTORY: "موجودی کالا",
    OpeningBatchLine.KIND_OTHER_ACCOUNT: "سایر حساب‌ها",
}
# party_mode -> (control account, direction)
PARTY_MODES = {
    "ar": ("1104", OpeningBatchLine.DIR_DEBIT, "طلب ما از او"),
    "ap": ("2101", OpeningBatchLine.DIR_CREDIT, "بدهی ما به او"),
    "ar_advance": ("1104", OpeningBatchLine.DIR_CREDIT, "پیش‌دریافت از مشتری"),
    "ap_advance": ("2101", OpeningBatchLine.DIR_DEBIT, "پیش‌پرداخت به تأمین‌کننده"),
}
ROW_KEYS = ("kind", "target", "party_mode", "direction", "qty", "amount", "description")
EMPTY_ROW = {"kind": OpeningBatchLine.KIND_CASH_BANK, "target": "", "party_mode": "ar", "direction": "debit", "qty": "", "amount": "", "description": ""}


def _section() -> dict:
    return next(sec for sec in NAV_SECTIONS if sec["id"] == "tools")


def _rows_from_post(data) -> list[dict]:
    lists = [data.getlist(f"line_{key}") for key in ROW_KEYS]
    count = max((len(lst) for lst in lists), default=0)
    rows = []
    for i in range(count):
        rows.append({key: (lst[i] if i < len(lst) else "")[:200] for key, lst in zip(ROW_KEYS, lists)})
    return rows


def _line_inputs(rows: list[dict], unit: str) -> list[OpeningLineInput]:
    lines: list[OpeningLineInput] = []
    for idx, row in enumerate(rows, start=1):
        if not row["target"] and not row["amount"].strip():
            continue
        kind = row["kind"]
        if kind not in KIND_LABELS:
            raise FormInputError(f"{row_prefix(idx)}نوع ردیف نامعتبر است.")
        amount = parse_form_amount(row["amount"], unit, label="مبلغ", row=idx)
        if amount <= 0:
            raise FormInputError(f"{row_prefix(idx)}مبلغ را وارد کنید.")
        kwargs: dict = {"line_kind": kind, "direction": OpeningBatchLine.DIR_DEBIT, "amount_rial": amount,
                        "description": row["description"].strip()}
        if kind == OpeningBatchLine.KIND_OTHER_ACCOUNT:
            if not row["target"]:
                raise FormInputError(f"{row_prefix(idx)}حساب را انتخاب کنید.")
            kwargs["account"] = row["target"]
            if row["direction"] not in (OpeningBatchLine.DIR_DEBIT, OpeningBatchLine.DIR_CREDIT):
                raise FormInputError(f"{row_prefix(idx)}بدهکار یا بستانکار بودن را انتخاب کنید.")
            kwargs["direction"] = row["direction"]
        else:
            target_id = parse_form_id(row["target"], missing_message=f"{row_prefix(idx)}{KIND_LABELS[kind]} را انتخاب کنید.")
            if kind == OpeningBatchLine.KIND_CASH_BANK:
                kwargs["financial_account"] = target_id
            elif kind == OpeningBatchLine.KIND_PARTY:
                mode = PARTY_MODES.get(row["party_mode"])
                if mode is None:
                    raise FormInputError(f"{row_prefix(idx)}وضعیت حساب شخص را انتخاب کنید.")
                kwargs["party"] = target_id
                kwargs["party_account_code"], kwargs["direction"] = mode[0], mode[1]
            else:
                kwargs["item"] = target_id
                kwargs["qty_milli"] = parse_form_qty(row["qty"], label="تعداد", row=idx)
        lines.append(OpeningLineInput(**kwargs))
    if not lines:
        raise FormInputError("دست‌کم یک ردیف با مبلغ وارد کنید.")
    return lines


def _line_title(line: dict) -> str:
    kind = line["line_kind"]
    if kind == OpeningBatchLine.KIND_CASH_BANK:
        return line["financial_account"].name
    if kind == OpeningBatchLine.KIND_PARTY:
        for code, direction, label in PARTY_MODES.values():
            if code == line["party_account_code"] and direction == line["direction"]:
                return f"{line['party'].name} — {label}"
        return line["party"].name
    if kind == OpeningBatchLine.KIND_INVENTORY:
        return line["item"].name
    acc = line.get("account")
    return f"{acc.code} — {acc.name}" if acc is not None else line["description"]


@login_required
@require_http_methods(["GET", "POST"])
def opening_balance_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_MANUAL_JOURNAL, resource_type="OpeningBatch", ip_address=ip_addr
    )
    unit = business.display_currency
    section = _section()
    posted_batch = (
        OpeningBatch.objects.filter(business=business, status=OpeningBatch.STATUS_POSTED)
        .select_related("fiscal_year", "journal_entry")
        .first()
    )
    data = request.POST if request.method == "POST" else None
    today = format_jalali(today_tehran(), persian_digits=True)
    form_values = {
        "effective_date_jalali": (data or {}).get("effective_date_jalali", today),
        "description": (data or {}).get("description", "سند افتتاحیه شروع کار"),
    }
    rows = (_rows_from_post(data) if data is not None else []) or [dict(EMPTY_ROW)]
    error_message = ""

    if data is not None:
        action = data.get("action", "review")
        try:
            if action == "reverse":
                batch = get_object_or_404(OpeningBatch, pk=data.get("batch_id"), business=business)
                rev_date = parse_form_date(data.get("reverse_date_jalali", ""), label="تاریخ معکوس")
                reverse_opening_balance(
                    batch=batch,
                    effective_date=rev_date,
                    reason=data.get("reason", ""),
                    actor=request.user,
                    ip_address=ip_addr,
                    # the danger confirm box above is the user's confirmation;
                    # a «block» cash/bank account still refuses.
                    confirm_warnings=True,
                )
                messages.success(request, "اطلاعات اول دوره معکوس شد.")
                return redirect("treasury:opening_balance")

            eff_date = parse_form_date(form_values["effective_date_jalali"], label="تاریخ اول دوره")
            line_inputs = _line_inputs(rows, unit)
            if action == "post":
                batch = post_opening_balance(
                    business=business,
                    effective_date=eff_date,
                    lines=line_inputs,
                    actor=request.user,
                    description=form_values["description"] or "سند افتتاحیه شروع کار",
                    ip_address=ip_addr,
                )
                messages.success(request, f"اطلاعات اول دوره با شماره سند {to_persian_digits(batch.journal_entry.number)} ثبت قطعی شد.")
                return redirect("treasury:opening_balance")
            if action == "review":
                preview = preview_opening_balance(business=business, lines=line_inputs)
                errors: list[str] = []
                if posted_batch is not None:
                    errors.append("اطلاعات اول دوره قبلاً ثبت شده است؛ برای اصلاح، اول آن را معکوس کنید.")
                fy = FiscalYear.objects.filter(business=business, start_date__lte=eff_date, end_date__gte=eff_date).first()
                if fy is None or fy.status != FiscalYear.STATUS_OPEN:
                    errors.append("سال مالی باز متناظر با تاریخ اول دوره یافت نشد.")
                review_lines = [
                    {"title": _line_title(ln), "kind": KIND_LABELS[ln["line_kind"]], "direction": ln["direction"],
                     "amount": ln["amount_rial"], "qty_milli": ln.get("qty_milli"),
                     "unit_name": ln["item"].base_unit if ln.get("item") else ""}
                    for ln in preview["lines"]
                ]
                equity = Account.objects.filter(business=business, code=preview["equity_account_code"]).first()
                return render(
                    request,
                    "treasury/opening_review.html",
                    {
                        "business": business,
                        "section": section,
                        "form_values": form_values,
                        "rows": rows,
                        "preview": preview,
                        "equity_account": equity,
                        "review_lines": review_lines,
                        "errors": errors,
                        "effective_date": eff_date,
                        "unit": unit,
                    },
                )
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    open_fy = FiscalYear.objects.filter(business=business, status=FiscalYear.STATUS_OPEN).order_by("-start_date").first()
    return render(
        request,
        "treasury/opening.html",
        {
            "business": business,
            "section": section,
            "posted_batch": posted_batch,
            "form_values": form_values,
            "rows": rows,
            "error_message": error_message,
            "today_jalali": today,
            "unit_label": "تومان" if unit == "toman" else "ریال",
            "party_modes": [(key, label) for key, (_, _, label) in PARTY_MODES.items()],
            "financial_accounts": FinancialAccount.objects.filter(business=business, is_active=True).order_by("name"),
            "parties": Party.objects.filter(business=business, is_active=True, is_system=False).order_by("name"),
            "goods_items": Item.objects.filter(business=business, item_type=Item.TYPE_GOODS, is_active=True).order_by("code"),
            "other_accounts": Account.objects.filter(
                business=business, is_postable=True, is_active=True, control_dimension_type=Account.DIM_NONE
            ).exclude(code__in=CONTROL_ACCOUNT_CODES | CLOSING_ONLY_ACCOUNT_CODES).order_by("code"),
            "reconciliation": control_reconciliation_report(fiscal_year=open_fy) if open_fy else None,
        },
    )

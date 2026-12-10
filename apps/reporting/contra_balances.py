"""Batch 5-C: «حساب‌های خلاف ماهیت» — accounts (and their persons / boxes) whose balance is on the
side opposite to their nature (from Account.normal_balance), e.g. a negative cash box or a customer
who has paid more than he owes. Built on the level-4 trial balance."""
from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET

from apps.core.context_processors import get_request_business
from apps.core.form_inputs import form_error_message, parse_form_date
from apps.core.listing import fa_money, section
from apps.core.permissions import PERM_VIEW_PROFIT_COST
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.simple_mode import simple_mode_lock_redirect
from apps.core.types import format_jalali, today_tehran
from apps.ledger.models import Account, FiscalYear
from apps.ledger.reports import trial_balance_report


def contra_balance_rows(fiscal_year: FiscalYear, date_to=None) -> list[dict]:
    rep = trial_balance_report(fiscal_year=fiscal_year, level=4, columns=2, date_to=date_to)
    normals = dict(Account.objects.filter(business=fiscal_year.business).values_list("id", "normal_balance"))
    out = []
    for row in rep["rows"]:
        normal = normals.get(row.account_id)
        if normal == Account.BALANCE_DEBIT and row.ending_credit > 0:
            out.append({"row": row, "side": "بستانکار", "amount": row.ending_credit, "normal": "بدهکار"})
        elif normal == Account.BALANCE_CREDIT and row.ending_debit > 0:
            out.append({"row": row, "side": "بدهکار", "amount": row.ending_debit, "normal": "بستانکار"})
    return out


@login_required
@require_GET
def contra_balances_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(request.user, business, PERM_VIEW_PROFIT_COST, resource_type="Report",
                                ip_address=extract_client_ip(request), action_label="contra_balances")
    locked = simple_mode_lock_redirect(request, business)
    if locked is not None:
        return locked
    error_message = ""
    date_to = today_tehran()
    raw = (request.GET.get("date_to") or "").strip()
    if raw:
        try:
            date_to = parse_form_date(raw, label="تا تاریخ")
        except ValidationError as exc:
            error_message = form_error_message(exc)
    fy = FiscalYear.objects.filter(business=business, start_date__lte=date_to, end_date__gte=date_to).first()
    rows = []
    if fy is not None:
        try:
            rows = contra_balance_rows(fy, date_to)
        except ValidationError as exc:
            error_message = form_error_message(exc)
    elif not error_message:
        error_message = "سال مالی این تاریخ پیدا نشد."
    unit = business.display_currency
    return render(request, "reporting/contra_balances.html", {
        "business": business,
        "rows": [{"code": r["row"].code, "name": r["row"].name, "side": r["side"], "normal": r["normal"],
                  "amount": fa_money(r["amount"], unit)} for r in rows],
        "date_to": format_jalali(date_to, persian_digits=True),
        "error_message": error_message,
        "section": section("reports"),
    })

"""Treasury views: Accounts, Turnover, Opening Balance, Cash Transactions, Allocations, and P-03 Cash Sale."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.commerce.models import Invoice, OpeningPartyBalance
from apps.core.context_processors import get_request_business
from apps.commerce.previews import amount_input_text
from apps.core.listing import section as listing_section
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_CHANGE_NEGATIVE_POLICY,
    PERM_POST_DOCUMENT,
    PERM_VIEW_PROFIT_COST,
    PERM_VIEW_REPORTS,
)
from apps.core.services import (
    extract_client_ip,
    has_business_permission,
    require_business_permission,
)
from apps.core.types import (
    amount_in_words,
    format_jalali,
    jalali_to_gregorian,
    normalize_digits,
    parse_rial,
    to_persian_digits,
)
from apps.treasury.allocations import (
    get_accrued_expense_open_amount,
    get_source_remaining_capacity,
)
from apps.treasury.models import (
    Allocation,
    CashMovement,
    CashTransaction,
    FinancialAccount,
)
from apps.treasury.services import (
    allocate_amount,
    create_financial_account,
    get_financial_account_balance,
    get_invoice_open_balance,
    get_opening_balance_open_amount,
    get_party_unused_credit_1104,
    get_party_unused_debit_2101,
    get_source_remaining_capacity,
    release_allocation,
    reverse_cash_transaction,
    suggest_fifo_allocations,
    update_financial_account_negative_policy,
)


@login_required
@require_http_methods(["GET", "POST"])
def financial_account_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="FinancialAccount", ip_address=ip_addr
    )

    if request.method == "POST":
        # Review 1: store the number in ASCII digits, so a search for
        # «6104» also finds a number typed as «۶۱۰۴» (normalize_digits is
        # imported at module level; no local import here — a function-level
        # import would shadow it and break GET requests).
        action = request.POST.get("action", "create")
        try:
            if action == "policy":
                fa = get_object_or_404(
                    FinancialAccount, pk=request.POST.get("account_id"), business=business
                )
                update_financial_account_negative_policy(
                    financial_account=fa,
                    negative_balance_policy=request.POST.get("negative_balance_policy", FinancialAccount.NEG_BLOCK),
                    reason=request.POST.get("reason", ""),
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"سیاست مانده منفی «{fa.name}» تغییر یافت.")
            elif action == "edit":
                require_business_permission(
                    request.user, business, PERM_ADD_ACCOUNT, resource_type="FinancialAccount", ip_address=ip_addr
                )
                fa = get_object_or_404(
                    FinancialAccount, pk=request.POST.get("account_id"), business=business
                )
                fa.name = (request.POST.get("name") or fa.name).strip()
                fa.account_number = normalize_digits((request.POST.get("account_number") or "").strip())
                fa.is_active = request.POST.get("is_active", "on") == "on"
                if fa.account_type == FinancialAccount.TYPE_CASH:
                    fa.is_petty_cash = request.POST.get("is_petty_cash") == "on"
                    fa.holder_name = (request.POST.get("holder_name") or "").strip()[:150] if fa.is_petty_cash else ""
                fa.save()
                messages.success(request, f"حساب «{fa.name}» ویرایش شد.")
            else:
                raw_type = request.POST.get("account_type", FinancialAccount.TYPE_CASH)
                fa = create_financial_account(
                    business=business,
                    account_type=FinancialAccount.TYPE_CASH if raw_type == "petty" else raw_type,
                    is_petty_cash=raw_type == "petty",
                    holder_name=request.POST.get("holder_name", ""),
                    name=request.POST.get("name", ""),
                    account_number=normalize_digits(request.POST.get("account_number", "")),
                    negative_balance_policy=request.POST.get("negative_balance_policy", FinancialAccount.NEG_BLOCK),
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"حساب مالی «{fa.name}» ایجاد شد.")
            return redirect("treasury:account_list")
        except (ValueError, ValidationError) as exc:
            messages.error(request, exc.message if hasattr(exc, "message") else str(exc))

    can_view_full = has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST)
    from apps.core.listing import parse_sort, persian_letters_expr

    # List-print fix: explicit sort. Default: name (Persian alphabetical),
    # keeping the existing account-type grouping first.
    account_sorts = {
        "name": ("نام (الفبا)", ("account_type", persian_letters_expr("name"), "id")),
        "name_desc": ("نام (عکس الفبا)", ("account_type", persian_letters_expr("name").desc(), "-id")),
    }
    sort_key, (_sort_label, sort_order) = parse_sort(request, account_sorts, "name")
    accounts = FinancialAccount.objects.filter(business=business).order_by(*sort_order)
    account_type = request.GET.get("type", "")
    pick_turnover = request.GET.get("pick") == "turnover"
    if account_type in {FinancialAccount.TYPE_BANK, FinancialAccount.TYPE_CASH}:
        accounts = accounts.filter(account_type=account_type)
    elif account_type == "petty":
        accounts = accounts.filter(is_petty_cash=True)
    # Phase 5: the accounts list finally has a search box (it was the only
    # list without one); name or account number, Persian digits normalised.
    query = (request.GET.get("q", "") or "").strip()
    if query:
        from django.db.models import Q

        from apps.core.listing import account_number_norm_expr

        digits = normalize_digits(query)
        # Review 1 (CWE-203): the masked number shows only the last 4 digits
        # to users without view_profit_cost — they may only match that
        # visible suffix (a query of at most 4 digits); the full number is
        # searchable only with the permission.
        # Review 2: normalise the STORED number too — numbers saved before
        # digit normalisation may hold Persian/Arabic digits, even mixed
        # with ASCII, which neither digit form of the query can match.
        accounts = accounts.annotate(number_norm=account_number_norm_expr())
        if can_view_full:
            accounts = accounts.filter(
                Q(name__icontains=query) | Q(number_norm__icontains=digits)
            )
        elif digits and len(digits) <= 4:
            accounts = accounts.filter(
                Q(name__icontains=query) | Q(number_norm__iendswith=digits)
            )
        else:
            accounts = accounts.filter(Q(name__icontains=query))
    account_rows = [
        {
            "obj": acc,
            "display_number": acc.masked_account_number(can_view_full=can_view_full),
            "settled_balance": get_financial_account_balance(acc, bucket=CashMovement.BUCKET_SETTLED),
            "in_transit_balance": get_financial_account_balance(acc, bucket=CashMovement.BUCKET_IN_TRANSIT),
        }
        for acc in accounts
    ]
    from apps.core.listing import chips, fa_money, section

    unit = business.display_currency
    can_edit = has_business_permission(request.user, business, PERM_ADD_ACCOUNT)
    can_policy = has_business_permission(request.user, business, PERM_CHANGE_NEGATIVE_POLICY)
    base = reverse("treasury:account_list")
    records = []
    for row in account_rows:
        acc = row["obj"]
        turnover = reverse("treasury:account_turnover", args=[acc.id])
        links = [] if pick_turnover else [("گردش", turnover)]
        if (can_edit or can_policy) and not pick_turnover:
            links.append(("ویرایش", f"{base}?edit={acc.id}" + (f"&type={account_type}" if account_type else "")))
        in_transit = fa_money(row["in_transit_balance"], unit) if row["in_transit_balance"] else ""
        records.append(
            {
                "title": acc.name,
                "url": turnover if pick_turnover else "",
                "meta": ("تنخواه" + (f" · {acc.holder_name}" if acc.holder_name else "") if acc.is_petty_cash else acc.get_account_type_display())
                + (f" · {row['display_number']}" if acc.account_number else ""),
                "amount": "مانده: " + fa_money(row["settled_balance"], unit) + (f" · در راه: {in_transit}" if in_transit else ""),
                "badge": None if acc.is_active else ("reversed", "غیرفعال"),
                "cells": [acc.name, "تنخواه" if acc.is_petty_cash else acc.get_account_type_display(), row["display_number"] or "—",
                          fa_money(row["settled_balance"], unit), in_transit or "—"],
                "links": links,
            }
        )
    editing = None
    if (can_edit or can_policy) and request.GET.get("edit", "").isdigit():
        editing = FinancialAccount.objects.filter(business=business, pk=int(request.GET["edit"])).first()
    sec = section("bank")
    return render(
        request,
        "treasury/accounts.html",
        {
            "business": business,
            "account_rows": account_rows,
            "account_type": account_type,
            "pick_turnover": pick_turnover,
            "query": query,
            "records": records,
            "editing": editing,
            "can_edit": can_edit,
            "can_policy": can_policy,
            "form_open": request.method == "POST",
            "type_chips": [] if pick_turnover else chips(base, "type", [("", "همه"), ("cash", "صندوق‌ها"), ("bank", "حساب‌های بانکی"), ("petty", "تنخواه‌ها")], account_type, keep={"q": query, "sort": sort_key}),
            # Review 1: the live search form must keep the selected account
            # type, or typing drops it (same pattern as the other lists).
            # Review 2: the turnover picker must also keep pick=turnover in
            # its search requests, or a search leaves picker mode.
            "filter_hidden": [("type", account_type)] + ([("pick", "turnover")] if pick_turnover else []),
            "list_columns": ["عنوان", "نوع", "شماره حساب", "مانده", "در راه"],
            "sort_options": [(key, label) for key, (label, _order) in account_sorts.items()],
            "sort_current": sort_key,
            "section": sec,
        },
    )


def _turnover_rows(business, fa, date_from=None, date_to=None):
    """Shared by the turnover page and its print view: movements with the
    running settled balance (the same running-balance computation).

    With a date range, the running balance starts from the settled
    balance of all movements before date_from (the opening balance of
    the range), so a filtered page never restarts the balance at zero.
    Returns (rows, settled_balance, in_transit_balance, opening_settled).
    """
    movements = list(
        CashMovement.objects.filter(business=business, financial_account=fa).order_by(
            "effective_date", "id"
        )
    )
    opening_settled = 0
    running_settled = 0
    rows = []
    for mv in movements:
        if mv.bucket == CashMovement.BUCKET_SETTLED:
            delta = mv.amount_rial if mv.direction == CashMovement.DIR_IN else -mv.amount_rial
        else:
            delta = 0
        if date_from is not None and mv.effective_date < date_from:
            opening_settled += delta
            continue
        if date_to is not None and mv.effective_date > date_to:
            continue
        running_settled += delta
        rows.append({"mv": mv, "running_settled": opening_settled + running_settled})
    return (
        rows,
        get_financial_account_balance(fa, bucket=CashMovement.BUCKET_SETTLED),
        get_financial_account_balance(fa, bucket=CashMovement.BUCKET_IN_TRANSIT),
        opening_settled,
    )


@login_required
@require_GET
def financial_account_turnover_view(request: HttpRequest, account_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="FinancialAccount",
        resource_id=str(account_id),
        ip_address=extract_client_ip(request),
    )

    fa = get_object_or_404(FinancialAccount, pk=account_id, business=business)

    # Phase 3 (UI redesign §3): visible Jalali date-range filter; an
    # invalid date shows an error and falls back to the full list.
    raw_from = (request.GET.get("date_from") or "").strip()
    raw_to = (request.GET.get("date_to") or "").strip()
    date_from = date_to = None
    error = ""
    try:
        if raw_from:
            date_from = jalali_to_gregorian(raw_from)
        if raw_to:
            date_to = jalali_to_gregorian(raw_to)
    except ValueError:
        error = "فرمت تاریخ شمسی نامعتبر است (مثال: 1405/01/01)."
        date_from = date_to = None
    if date_from is not None and date_to is not None and date_from > date_to:
        error = "تاریخ «از» نمی‌تواند بعد از تاریخ «تا» باشد."
        date_from = date_to = None

    rows, settled_balance, in_transit_balance, opening_settled = _turnover_rows(
        business, fa, date_from=date_from, date_to=date_to
    )

    export_fmt = request.GET.get("export")
    if export_fmt in ("csv", "xlsx"):
        from apps.core.doclinks import doc_title
        from apps.reporting.exporters import export_report_bytes

        headers = ["تاریخ", "سرفصل", "جهت", "روش", "مبلغ (ریال)", "مانده قطعی تجمعی (ریال)", "مبدأ"]
        export_rows = [
            [
                format_jalali(r["mv"].effective_date, persian_digits=False),
                r["mv"].get_bucket_display(),
                r["mv"].get_direction_display(),
                r["mv"].get_method_display(),
                r["mv"].amount_rial,
                r["running_settled"],
                doc_title(r["mv"].source_type, r["mv"].source_id),
            ]
            for r in rows
        ]
        payload, content_type, ext = export_report_bytes(
            business=business,
            actor=request.user,
            report_key="account_turnover",
            file_format=export_fmt,
            headers=headers,
            rows=export_rows,
            ip_address=extract_client_ip(request),
        )
        resp = HttpResponse(payload, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="account_turnover_{fa.id}.{ext}"'
        return resp

    return render(
        request,
        "treasury/account_turnover.html",
        {
            "business": business,
            "account": fa,
            "rows": rows,
            "settled_balance": settled_balance,
            "in_transit_balance": in_transit_balance,
            "opening_settled": opening_settled,
            "date_filtered": date_from is not None or date_to is not None,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "error": error,
        },
    )


@login_required
@require_GET
def financial_account_turnover_print_view(request: HttpRequest, account_id: int) -> HttpResponse:
    """Phase 2: standalone A4 print of one financial account's turnover."""
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="FinancialAccount",
        resource_id=str(account_id),
        ip_address=extract_client_ip(request),
    )

    fa = get_object_or_404(FinancialAccount, pk=account_id, business=business)

    # CodeRabbit review 2 on PR #5, Major: the print link used to drop the
    # selected date range, so the print showed every movement while the
    # page showed the filtered range. Parse the same dates (same
    # validation as the display view) and pass them to _turnover_rows.
    raw_from = (request.GET.get("date_from") or "").strip()
    raw_to = (request.GET.get("date_to") or "").strip()
    date_from = date_to = None
    error = ""
    try:
        if raw_from:
            date_from = jalali_to_gregorian(raw_from)
        if raw_to:
            date_to = jalali_to_gregorian(raw_to)
    except ValueError:
        error = "فرمت تاریخ شمسی نامعتبر است (مثال: 1405/01/01)."
        date_from = date_to = None
    if date_from is not None and date_to is not None and date_from > date_to:
        error = "تاریخ «از» نمی‌تواند بعد از تاریخ «تا» باشد."
        date_from = date_to = None

    rows, settled_balance, in_transit_balance, opening_settled = _turnover_rows(
        business, fa, date_from=date_from, date_to=date_to
    )
    return render(
        request,
        "treasury/account_turnover_print.html",
        {
            "business": business,
            "account": fa,
            "rows": rows,
            "settled_balance": settled_balance,
            "in_transit_balance": in_transit_balance,
            "opening_settled": opening_settled,
            "date_filtered": date_from is not None or date_to is not None,
            "raw_from": raw_from,
            "raw_to": raw_to,
            "error": error,
            "doc_title": f"گردش {fa.name}",
            "page_size": "A4",
            "back_url": reverse("treasury:account_turnover", args=[fa.id]),
        },
    )


def _allocation_amount(post, business) -> int:
    """Settlement amount typed in the display unit ("amount"); "amount_rial" kept for old clients."""
    from apps.core.form_inputs import parse_form_amount

    if "amount" in post:
        return parse_form_amount(post.get("amount"), business.display_currency, label="مبلغ تسویه")
    return parse_rial(post.get("amount_rial") or "0")


def allocation_target_label(al: Allocation) -> str:
    if al.target_type == Allocation.TARGET_INVOICE:
        inv = Invoice.objects.filter(pk=al.target_id).only("invoice_type", "number").first()
        return f"{inv.get_invoice_type_display()} {to_persian_digits(inv.number or '')}".strip() if inv else "فاکتور"
    if al.target_type in (Allocation.TARGET_ACCRUED_EXPENSE, Allocation.TARGET_REFUND):
        tx = CashTransaction.objects.filter(pk=al.target_id).only("tx_type", "number").first()
        return f"{tx.get_tx_type_display()} {to_persian_digits(tx.number or '')}".strip() if tx else al.get_target_type_display()
    return al.get_target_type_display()


def allocation_source_label(al: Allocation) -> str:
    if al.source_type == Allocation.SOURCE_CASH_TX:
        tx = CashTransaction.objects.filter(pk=al.source_id).only("tx_type", "number").first()
        return f"{tx.get_tx_type_display()} {to_persian_digits(tx.number or '')}".strip() if tx else al.get_source_type_display()
    if al.source_type == Allocation.SOURCE_RETURN_CREDIT:
        inv = Invoice.objects.filter(pk=al.source_id).only("invoice_type", "number").first()
        return f"{inv.get_invoice_type_display()} {to_persian_digits(inv.number or '')}".strip() if inv else al.get_source_type_display()
    if al.source_type in (Allocation.SOURCE_CHEQUE_IN, Allocation.SOURCE_CHEQUE_OUT):
        from apps.treasury.cheques import cheque_title
        from apps.treasury.models import Cheque

        ch = Cheque.objects.filter(pk=al.source_id).first()
        return cheque_title(ch) if ch else al.get_source_type_display()
    return al.get_source_type_display()


def allocation_rows(allocs, unit: str, *, label=allocation_target_label, can_release: bool = False) -> list[dict]:
    from apps.core.listing import fa_money

    return [
        {
            "label": label(al),
            "amount": fa_money(al.amount_rial, unit),
            "status": al.status,
            "reason": al.release_reason,
            "release_url": reverse("treasury:allocation_release", args=[al.id])
            if can_release and al.status == Allocation.STATUS_ACTIVE
            else "",
        }
        for al in allocs
    ]


def allocation_targets(targets, unit: str) -> list[tuple[str, str]]:
    from apps.core.listing import fa_money

    return [(f"{t_type}:{t_id}", f"{lbl} — مانده {fa_money(ob, unit)}") for t_type, t_id, lbl, ob in targets]


TX_FILTERS = [
    ("", "همه"),
    ("receipt", "دریافت"),
    ("payment", "پرداخت"),
    ("expense", "هزینه"),
    ("transfer", "انتقال"),
    ("other", "سایر"),
]
TX_FILTER_TYPES = {
    "receipt": {CashTransaction.TX_RECEIPT, CashTransaction.TX_VENDOR_REFUND},
    "payment": {CashTransaction.TX_PAYMENT, CashTransaction.TX_CUSTOMER_REFUND},
    "expense": {CashTransaction.TX_EXPENSE_CASH, CashTransaction.TX_EXPENSE_ACCRUED},
    "transfer": {CashTransaction.TX_TRANSFER, CashTransaction.TX_POS_SETTLEMENT},
    "other": {CashTransaction.TX_OWNER_DRAW, CashTransaction.TX_OWNER_CONTRIBUTION, CashTransaction.TX_FREE_CASH_ENTRY, CashTransaction.TX_OTHER_INCOME},
}


@login_required
@require_GET
def cash_tx_list_view(request: HttpRequest) -> HttpResponse:
    """«فهرست دریافت و پرداخت» (5c). New documents are made in treasury:tx_create."""
    from apps.core.listing import chips, fa_date, fa_money, fa_number, section, status_badge

    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="CashTransaction", ip_address=extract_client_ip(request)
    )
    group = (request.GET.get("group") or "").strip()
    query = (request.GET.get("q") or "").strip()[:150]
    transactions = CashTransaction.objects.filter(business=business).select_related(
        "financial_account", "destination_financial_account", "party", "contra_account"
    )
    if group in TX_FILTER_TYPES:
        transactions = transactions.filter(tx_type__in=TX_FILTER_TYPES[group])
    else:
        group = ""
    show_deleted = request.GET.get("show") == "deleted"
    if show_deleted:
        transactions = transactions.filter(status=CashTransaction.STATUS_REVERSED)
    else:
        transactions = transactions.exclude(status=CashTransaction.STATUS_REVERSED)
    if query:
        normalized = normalize_digits(query)
        matches = Q(party__name__icontains=query) | Q(description__icontains=query)
        if normalized.isascii() and normalized.isdecimal() and len(normalized) <= 18:
            matches |= Q(number=int(normalized))
        transactions = transactions.filter(matches)
    from django.db.models import F

    from apps.core.listing import paginate_list, parse_sort, persian_letters_expr

    # List-print fix: person-first rows + explicit sort. Default: newest first.
    tx_sorts = {
        "date_desc": ("جدیدترین اول", ("-effective_date", F("number").desc(nulls_last=True), "-id")),
        "date_asc": ("قدیمی‌ترین اول", ("effective_date", F("number").asc(nulls_last=True), "id")),
        "name": ("نام شخص (الفبا)", (persian_letters_expr("party__name"), F("number").asc(nulls_last=True), "id")),
        "name_desc": ("نام شخص (عکس الفبا)", (persian_letters_expr("party__name").desc(), F("number").desc(nulls_last=True), "-id")),
        "number": ("شمارهٔ سند (صعودی)", (F("number").asc(nulls_last=True), "id")),
        "number_desc": ("شمارهٔ سند (نزولی)", (F("number").desc(nulls_last=True), "-id")),
        "amount_desc": ("مبلغ (بیشترین اول)", ("-amount_rial", F("number").desc(nulls_last=True), "-id")),
        "amount_asc": ("مبلغ (کمترین اول)", ("amount_rial", F("number").asc(nulls_last=True), "id")),
    }
    sort_key, (_sort_label, sort_order) = parse_sort(request, tx_sorts, "date_desc")
    page_obj, pagination = paginate_list(request, transactions.order_by(*sort_order))
    transactions = list(page_obj.object_list)

    unit = business.display_currency
    records = []
    for t in transactions:
        counterpart = t.party.name if t.party else (t.contra_account.name if t.contra_account else "")
        if t.tx_type == CashTransaction.TX_TRANSFER and t.destination_financial_account:
            counterpart = f"به {t.destination_financial_account.name}"
        account = t.financial_account.name if t.financial_account else "—"
        number_text = fa_number(t.number) if t.number else "پیش‌نویس"
        records.append(
            {
                # List-print fix: the person/account is the row identity;
                # the type + number is the muted second line. A row with
                # no counterpart falls back to type + number as its title.
                "title": counterpart or f"{t.get_tx_type_display()} {number_text}",
                "url": reverse("treasury:tx_detail", args=[t.id]),
                "meta": f"{t.get_tx_type_display()} {number_text}" + (f" · {account}" if account != "—" else ""),
                "date": fa_date(t.effective_date),
                "amount": fa_money(t.amount_rial, unit),
                "badge": status_badge(t.status, t.get_status_display()),
                "cells": [counterpart or "—", number_text, t.get_tx_type_display(), account, fa_date(t.effective_date), fa_money(t.amount_rial, unit)],
                "links": [("چاپ", reverse("treasury:tx_print", args=[t.id]))],
            }
        )
    return render(
        request,
        "treasury/transactions.html",
        {
            "business": business,
            "transactions": transactions,
            "records": records,
            "query": query,
            "group": group,
            "group_chips": _with_deleted_chip(
                chips(reverse("treasury:tx_list"), "group", TX_FILTERS, group, keep={"q": query, "sort": sort_key}),
                reverse("treasury:tx_list"), {"group": group, "q": query, "sort": sort_key}, show_deleted,
            ),
            # Review 2: the live search form must keep show=deleted while
            # the deleted-documents chip is active, or typing in q silently
            # swaps the deleted list back to the ordinary one.
            "filter_hidden": [("group", group)] + ([("show", "deleted")] if show_deleted else []),
            "pagination": pagination,
            "list_columns": ["شخص یا حساب", "شماره", "نوع", "صندوق یا بانک", "تاریخ", "مبلغ"],
            "sort_options": [(key, label) for key, (label, _order) in tx_sorts.items()],
            "sort_current": sort_key,
            "section": section("treasury"),
        },
    )


def _with_deleted_chip(chip_list: list[dict], base: str, keep: dict, show_deleted: bool) -> list[dict]:
    """Batch 3: deleted documents are hidden from lists; one chip shows them."""
    from urllib.parse import urlencode

    if show_deleted:
        for chip in chip_list:
            chip["active"] = False
    query = {k: v for k, v in keep.items() if v}
    query["show"] = "deleted"
    return [*chip_list, {"label": "حذف‌شده‌ها", "url": base + "?" + urlencode(query), "active": show_deleted}]


@login_required
@require_GET
def cash_tx_detail_view(request: HttpRequest, tx_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="CashTransaction",
        resource_id=str(tx_id),
        ip_address=extract_client_ip(request),
    )

    tx = get_object_or_404(
        CashTransaction.objects.select_related(
            "financial_account",
            "destination_financial_account",
            "party",
            "contra_account",
            "fiscal_year",
            "journal_entry",
        ),
        pk=tx_id,
        business=business,
    )

    active_allocations = list(
        Allocation.objects.filter(
            business=business,
            source_type=Allocation.SOURCE_CASH_TX,
            source_id=tx.id,
        ).order_by("id")
    )

    remaining_capacity = 0
    open_targets = []
    fifo_suggestions = []
    party_credit_1104 = 0
    party_debit_2101 = 0

    if tx.status == CashTransaction.STATUS_POSTED and tx.party is not None:
        party_credit_1104 = get_party_unused_credit_1104(business, tx.party)
        party_debit_2101 = get_party_unused_debit_2101(business, tx.party)

        if tx.tx_type in (CashTransaction.TX_RECEIPT, CashTransaction.TX_PAYMENT):
            remaining_capacity, party_obj, side = get_source_remaining_capacity(
                business, Allocation.SOURCE_CASH_TX, tx.id
            )
            fifo_suggestions = suggest_fifo_allocations(
                business=business,
                party=party_obj,
                side=side,
                available_amount=remaining_capacity,
            )
            if side == "customer":
                for inv in Invoice.objects.filter(
                    business=business, party=party_obj, invoice_type=Invoice.TYPE_SALES, status=Invoice.STATUS_POSTED
                ).order_by("effective_date", "id"):
                    ob = get_invoice_open_balance(inv)["open_balance"]
                    if ob > 0:
                        open_targets.append(("invoice", inv.id, f"فاکتور فروش {inv.number}", ob))
                for opb in OpeningPartyBalance.objects.filter(
                    business=business, party=party_obj, account_code="1104", direction="debit", status="posted"
                ):
                    ob = get_opening_balance_open_amount(opb)
                    if ob > 0:
                        open_targets.append(("opening_balance", opb.id, "ماندهٔ اول دورهٔ طلب", ob))
            else:
                for inv in Invoice.objects.filter(
                    business=business, party=party_obj, invoice_type=Invoice.TYPE_PURCHASE, status=Invoice.STATUS_POSTED
                ).order_by("effective_date", "id"):
                    ob = get_invoice_open_balance(inv)["open_balance"]
                    if ob > 0:
                        open_targets.append(("invoice", inv.id, f"فاکتور خرید {inv.number}", ob))
                for opb in OpeningPartyBalance.objects.filter(
                    business=business, party=party_obj, account_code="2101", direction="credit", status="posted"
                ):
                    ob = get_opening_balance_open_amount(opb)
                    if ob > 0:
                        open_targets.append(("opening_balance", opb.id, "ماندهٔ اول دورهٔ بدهی", ob))
                for acc_tx in CashTransaction.objects.filter(
                    business=business,
                    party=party_obj,
                    tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
                    status=CashTransaction.STATUS_POSTED,
                ).order_by("effective_date", "id"):
                    ob = get_accrued_expense_open_amount(acc_tx)
                    if ob > 0:
                        open_targets.append(("accrued_expense", acc_tx.id, f"هزینهٔ پرداخت‌نشدهٔ {acc_tx.number}", ob))

    refund_allocations = []
    if tx.tx_type in (CashTransaction.TX_CUSTOMER_REFUND, CashTransaction.TX_VENDOR_REFUND):
        refund_allocations = list(
            Allocation.objects.filter(
                business=business,
                target_type=Allocation.TARGET_REFUND,
                target_id=tx.id,
                status=Allocation.STATUS_ACTIVE,
            ).order_by("id")
        )

    return render(
        request,
        "treasury/tx_detail.html",
        {
            "business": business,
            "tx": tx,
            "allocations": active_allocations,
            "refund_allocations": refund_allocations,
            "remaining_capacity": remaining_capacity,
            "open_targets": open_targets,
            "fifo_suggestions": fifo_suggestions,
            "party_credit_1104": party_credit_1104,
            "party_debit_2101": party_debit_2101,
            "default_date": format_jalali(tx.effective_date, persian_digits=True),
            "allocation_rows": allocation_rows(
                active_allocations, business.display_currency,
                can_release=has_business_permission(request.user, business, PERM_POST_DOCUMENT),
            ),
            "refund_rows": allocation_rows(refund_allocations, business.display_currency, label=allocation_source_label),
            "target_options": allocation_targets(open_targets, business.display_currency),
            "remaining_text": amount_input_text(remaining_capacity, business.display_currency) if remaining_capacity else "",
            "allocate_url": reverse("treasury:tx_allocate", args=[tx.id]),
            "unit_label": "تومان" if business.display_currency == "toman" else "ریال",
            "section": listing_section("treasury"),
            "amount_words": amount_in_words(tx.amount_rial, business.display_currency),
            "can_edit_tx": _can_edit_tx(request, business, tx),
            "can_copy_tx": _can_copy_tx(request, business, tx),
        },
    )


@login_required
@require_GET
def cash_tx_print_view(request: HttpRequest, tx_id: int) -> HttpResponse:
    """Phase 2: standalone A5 print of one receipt/payment document
    (UI redesign phase 2, audit §4.2: receipts/payments print A5 portrait)."""
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="CashTransaction",
        resource_id=str(tx_id),
        ip_address=extract_client_ip(request),
    )

    tx = get_object_or_404(
        CashTransaction.objects.select_related(
            "financial_account",
            "destination_financial_account",
            "party",
            "contra_account",
            "fiscal_year",
            "journal_entry",
        ),
        pk=tx_id,
        business=business,
    )
    number = tx.number or ""
    return render(
        request,
        "treasury/tx_print.html",
        {
            "business": business,
            "tx": tx,
            "amount_words": amount_in_words(tx.amount_rial, business.display_currency),
            "doc_title": f"{tx.get_tx_type_display()} {number}".strip(),
            "doc_date": tx.effective_date,
            "page_size": "A5",
            "section_dark": listing_section("treasury").get("dark", "#4F46E5"),
            "back_url": reverse("treasury:tx_detail", args=[tx.id]),
        },
    )


@login_required
@require_POST
def cash_tx_allocate_view(request: HttpRequest, tx_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    tx = get_object_or_404(CashTransaction, pk=tx_id, business=business)
    try:
        target_spec = request.POST.get("target_spec", "")
        if ":" not in target_spec:
            raise ValidationError("مقصد تسویه نامعتبر است.")
        target_type, target_id_raw = target_spec.split(":", 1)
        amount_rial = _allocation_amount(request.POST, business)
        allocate_amount(
            business=business,
            source_type=Allocation.SOURCE_CASH_TX,
            source_id=tx.id,
            target_type=target_type,
            target_id=int(target_id_raw),
            amount_rial=amount_rial,
            actor=request.user,
            ip_address=extract_client_ip(request),
        )
        messages.success(request, "تسویه ثبت شد.")
    except (ValueError, ValidationError) as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    return redirect("treasury:tx_detail", tx_id=tx.pk)


@login_required
@require_POST
def allocation_release_view(request: HttpRequest, alloc_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    alloc = get_object_or_404(Allocation, pk=alloc_id, business=business)
    try:
        release_allocation(
            allocation=alloc,
            reason=request.POST.get("reason", ""),
            actor=request.user,
            ip_address=extract_client_ip(request),
        )
        messages.success(request, "تسویه لغو شد.")
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))

    if alloc.source_type == Allocation.SOURCE_CASH_TX:
        return redirect("treasury:tx_detail", tx_id=alloc.source_id)
    if alloc.source_type == Allocation.SOURCE_RETURN_CREDIT:
        return redirect("commerce:invoice_detail", invoice_id=alloc.source_id)
    if alloc.source_type in (Allocation.SOURCE_CHEQUE_IN, Allocation.SOURCE_CHEQUE_OUT):
        return redirect("treasury:cheque_detail", cheque_id=alloc.source_id)
    return redirect("treasury:tx_list")


def build_return_invoice_detail_context(business, inv: Invoice) -> dict:
    """Inject return-credit allocation panel context on return Invoice detail page (Fix-08)."""
    if inv.status != Invoice.STATUS_POSTED or inv.invoice_type not in (
        Invoice.TYPE_SALES_RETURN,
        Invoice.TYPE_PURCHASE_RETURN,
    ):
        return {}
    rem_cap, party_obj, side = get_source_remaining_capacity(
        business, Allocation.SOURCE_RETURN_CREDIT, inv.id
    )
    allocs = list(
        Allocation.objects.filter(
            business=business,
            source_type=Allocation.SOURCE_RETURN_CREDIT,
            source_id=inv.id,
        ).order_by("id")
    )
    target_inv_type = Invoice.TYPE_SALES if side == "customer" else Invoice.TYPE_PURCHASE
    open_targets = []
    for t_inv in Invoice.objects.filter(
        business=business, party=party_obj, invoice_type=target_inv_type, status=Invoice.STATUS_POSTED
    ).order_by("effective_date", "id"):
        ob = get_invoice_open_balance(t_inv)["open_balance"]
        if ob > 0:
            open_targets.append(("invoice", t_inv.id, f"{t_inv.get_invoice_type_display()} {t_inv.number}", ob))
    unit = business.display_currency
    return {
        "return_credit_remaining": rem_cap,
        "return_allocations": allocs,
        "open_return_targets": open_targets,
        "return_rows": allocation_rows(allocs, unit, can_release=True),
        "return_target_options": allocation_targets(open_targets, unit),
        "return_remaining_text": amount_input_text(rem_cap, unit) if rem_cap else "",
    }


def build_invoice_settlement_context(business, inv: Invoice) -> dict:
    """Open balance and the receipts/payments settled against a posted sales or purchase invoice."""
    if inv.status != Invoice.STATUS_POSTED or inv.invoice_type not in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE):
        return {}
    allocs = list(
        Allocation.objects.filter(
            business=business, target_type=Allocation.TARGET_INVOICE, target_id=inv.id
        ).order_by("id")
    )
    return {
        "invoice_open_balance": get_invoice_open_balance(inv)["open_balance"],
        "settlement_rows": allocation_rows(allocs, business.display_currency, label=allocation_source_label),
        # Batch 5-B: settle the rest with several rows (cash, card, transfer, cheque).
        "multi_pay_url": reverse("treasury:multi_pay") + f"?invoice={inv.id}",
    }


@login_required
@require_POST
def return_allocate_view(request: HttpRequest, invoice_id: int) -> HttpResponse:
    """Allocate return credit to an open invoice (Fix-08)."""
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    inv = get_object_or_404(Invoice, pk=invoice_id, business=business)
    try:
        target_spec = request.POST.get("target_spec", "")
        if ":" not in target_spec:
            raise ValidationError("مقصد تسویه نامعتبر است.")
        target_type, target_id_raw = target_spec.split(":", 1)
        amount_rial = _allocation_amount(request.POST, business)
        allocate_amount(
            business=business,
            source_type=Allocation.SOURCE_RETURN_CREDIT,
            source_id=inv.id,
            target_type=target_type,
            target_id=int(target_id_raw),
            amount_rial=amount_rial,
            actor=request.user,
            ip_address=extract_client_ip(request),
        )
        messages.success(request, "تسویه با اعتبار برگشت ثبت شد.")
    except (ValueError, ValidationError) as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    return redirect("commerce:invoice_detail", invoice_id=inv.pk)


@login_required
@require_POST
def cash_tx_reverse_view(request: HttpRequest, tx_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    tx = get_object_or_404(CashTransaction, pk=tx_id, business=business)
    try:
        rev_date = jalali_to_gregorian(
            request.POST.get("effective_date_jalali")
            or format_jalali(tx.effective_date, persian_digits=False)
        )
        reverse_cash_transaction(
            tx=tx,
            effective_date=rev_date,
            reason=request.POST.get("reason", ""),
            actor=request.user,
            confirm_warnings=request.POST.get("confirm_warnings") in ("true", "on", "1"),
            ip_address=extract_client_ip(request),
        )
        messages.success(request, f"سند شماره {tx.number} حذف شد. در «حذف‌شده‌ها» می‌ماند و بازگردانی می‌شود.")
    except (ValueError, ValidationError) as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    return redirect("treasury:tx_detail", tx_id=tx.pk)


@login_required
@require_GET
def cash_sale_create_view(request: HttpRequest) -> HttpResponse:
    """Old quick cash sale page: cash sales are made in the invoice form now (5b-3)."""
    return redirect(reverse("commerce:invoice_create") + "?type=sales&mode=cash")




def _can_edit_tx(request, business, tx) -> bool:
    """Section 12-B: «ویرایش» shown for posted documents the form can rebuild."""
    from apps.commerce.editing import cash_tx_edit_block_reason
    from apps.core.permissions import PERM_POST_DOCUMENT, PERM_REVERSE_DOCUMENT
    from apps.treasury.tx_forms import TYPE_TO_GROUP

    return (
        tx.status == CashTransaction.STATUS_POSTED
        and tx.tx_type in TYPE_TO_GROUP
        and not cash_tx_edit_block_reason(tx)
        and has_business_permission(request.user, business, PERM_POST_DOCUMENT)
        and has_business_permission(request.user, business, PERM_REVERSE_DOCUMENT)
    )


def _can_copy_tx(request, business, tx) -> bool:
    """Batch 3: «کپی» of a posted document and «بازگردانی» of a deleted one."""
    from apps.core.permissions import PERM_MANUAL_JOURNAL, PERM_POST_DOCUMENT
    from apps.treasury.tx_forms import TYPE_TO_GROUP

    if tx.status not in (CashTransaction.STATUS_POSTED, CashTransaction.STATUS_REVERSED):
        return False
    if tx.tx_type not in TYPE_TO_GROUP or tx.tx_type == CashTransaction.TX_FREE_CASH_ENTRY and not has_business_permission(request.user, business, PERM_MANUAL_JOURNAL):
        return False
    return has_business_permission(request.user, business, PERM_POST_DOCUMENT)

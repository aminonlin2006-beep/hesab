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
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_CHANGE_NEGATIVE_POLICY,
    PERM_VIEW_PROFIT_COST,
    PERM_VIEW_REPORTS,
)
from apps.core.services import (
    extract_client_ip,
    has_business_permission,
    require_business_permission,
)
from apps.core.types import (
    format_jalali,
    jalali_to_gregorian,
    normalize_digits,
    parse_rial,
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
                fa.account_number = (request.POST.get("account_number") or "").strip()
                fa.is_active = request.POST.get("is_active", "on") == "on"
                fa.save()
                messages.success(request, f"حساب «{fa.name}» ویرایش شد.")
            else:
                fa = create_financial_account(
                    business=business,
                    account_type=request.POST.get("account_type", FinancialAccount.TYPE_CASH),
                    name=request.POST.get("name", ""),
                    account_number=request.POST.get("account_number", ""),
                    negative_balance_policy=request.POST.get("negative_balance_policy", FinancialAccount.NEG_BLOCK),
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"حساب مالی «{fa.name}» ایجاد شد.")
            return redirect("treasury:account_list")
        except (ValueError, ValidationError) as exc:
            messages.error(request, exc.message if hasattr(exc, "message") else str(exc))

    can_view_full = has_business_permission(request.user, business, PERM_VIEW_PROFIT_COST)
    accounts = FinancialAccount.objects.filter(business=business).order_by("account_type", "name")
    account_type = request.GET.get("type", "")
    pick_turnover = request.GET.get("pick") == "turnover"
    if account_type in {FinancialAccount.TYPE_BANK, FinancialAccount.TYPE_CASH}:
        accounts = accounts.filter(account_type=account_type)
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
                "meta": acc.get_account_type_display() + (f" · {row['display_number']}" if acc.account_number else ""),
                "amount": "مانده: " + fa_money(row["settled_balance"], unit) + (f" · در راه: {in_transit}" if in_transit else ""),
                "badge": None if acc.is_active else ("reversed", "غیرفعال"),
                "cells": [acc.name, acc.get_account_type_display(), row["display_number"] or "—",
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
            "records": records,
            "editing": editing,
            "can_edit": can_edit,
            "can_policy": can_policy,
            "form_open": request.method == "POST",
            "type_chips": [] if pick_turnover else chips(base, "type", [("", "همه"), ("cash", "صندوق‌ها"), ("bank", "حساب‌های بانکی")], account_type),
            "list_columns": ["عنوان", "نوع", "شماره حساب", "مانده", "در راه"],
            "section": sec,
        },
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
    movements = list(
        CashMovement.objects.filter(business=business, financial_account=fa).order_by(
            "effective_date", "id"
        )
    )
    running_settled = 0
    rows = []
    for mv in movements:
        if mv.bucket == CashMovement.BUCKET_SETTLED:
            running_settled += mv.amount_rial if mv.direction == CashMovement.DIR_IN else -mv.amount_rial
        rows.append({"mv": mv, "running_settled": running_settled})

    return render(
        request,
        "treasury/account_turnover.html",
        {
            "business": business,
            "account": fa,
            "rows": rows,
            "settled_balance": get_financial_account_balance(fa, bucket=CashMovement.BUCKET_SETTLED),
            "in_transit_balance": get_financial_account_balance(fa, bucket=CashMovement.BUCKET_IN_TRANSIT),
        },
    )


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
    "other": {CashTransaction.TX_OWNER_DRAW, CashTransaction.TX_OWNER_CONTRIBUTION, CashTransaction.TX_FREE_CASH_ENTRY},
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
    if query:
        normalized = normalize_digits(query)
        matches = Q(party__name__icontains=query) | Q(description__icontains=query)
        if normalized.isascii() and normalized.isdecimal() and len(normalized) <= 18:
            matches |= Q(number=int(normalized))
        transactions = transactions.filter(matches)
    transactions = list(transactions.order_by("-effective_date", "-id")[:100])

    unit = business.display_currency
    records = []
    for t in transactions:
        counterpart = t.party.name if t.party else (t.contra_account.name if t.contra_account else "")
        if t.tx_type == CashTransaction.TX_TRANSFER and t.destination_financial_account:
            counterpart = f"به {t.destination_financial_account.name}"
        account = t.financial_account.name if t.financial_account else "—"
        number = fa_number(t.number) if t.number else "پیش‌نویس"
        records.append(
            {
                "title": f"{t.get_tx_type_display()} {number if t.number else ''}".strip(),
                "url": reverse("treasury:tx_detail", args=[t.id]),
                "meta": " · ".join(x for x in (counterpart, account if account != "—" else "") if x),
                "date": fa_date(t.effective_date),
                "amount": fa_money(t.amount_rial, unit),
                "badge": status_badge(t.status, t.get_status_display()),
                "cells": [number, t.get_tx_type_display(), counterpart or "—", account, fa_date(t.effective_date), fa_money(t.amount_rial, unit)],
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
            "group_chips": chips(reverse("treasury:tx_list"), "group", TX_FILTERS, group, keep={"q": query}),
            "filter_hidden": [("group", group)],
            "list_columns": ["شماره", "نوع", "شخص یا حساب", "صندوق یا بانک", "تاریخ", "مبلغ"],
            "section": section("treasury"),
        },
    )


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
                        open_targets.append(("opening_balance", opb.id, "مانده افتتاحیه ۱۱٠۴", ob))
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
                        open_targets.append(("opening_balance", opb.id, "مانده افتتاحیه ۲۱٠۱", ob))
                for acc_tx in CashTransaction.objects.filter(
                    business=business,
                    party=party_obj,
                    tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
                    status=CashTransaction.STATUS_POSTED,
                ).order_by("effective_date", "id"):
                    ob = get_accrued_expense_open_amount(acc_tx)
                    if ob > 0:
                        open_targets.append(("accrued_expense", acc_tx.id, f"هزینه معوق (P-11) {acc_tx.number}", ob))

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
            "default_date": format_jalali(tx.effective_date, persian_digits=False),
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
        amount_rial = parse_rial(request.POST.get("amount_rial") or "0")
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
    return {
        "return_credit_remaining": rem_cap,
        "return_allocations": allocs,
        "open_return_targets": open_targets,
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
        amount_rial = parse_rial(request.POST.get("amount_rial") or "0")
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
        messages.success(request, f"تراکنش شماره {tx.number} معکوس شد.")
    except (ValueError, ValidationError) as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    return redirect("treasury:tx_detail", tx_id=tx.pk)


@login_required
@require_GET
def cash_sale_create_view(request: HttpRequest) -> HttpResponse:
    """Old quick cash sale page: cash sales are made in the invoice form now (5b-3)."""
    return redirect(reverse("commerce:invoice_create") + "?type=sales&mode=cash")



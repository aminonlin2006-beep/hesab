"""Treasury views: Accounts, Turnover, Opening Balance, Cash Transactions, Allocations, and P-03 Cash Sale."""

from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.commerce.models import Invoice, OpeningPartyBalance, Party
from apps.commerce.services import InvoiceLineInput, ensure_walkin_party
from apps.core.context_processors import get_request_business
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_MANUAL_JOURNAL,
    PERM_POST_DOCUMENT,
    PERM_REVERSE_DOCUMENT,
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
    parse_qty_milli,
    parse_rial,
    today_tehran,
)
from apps.inventory.models import Item
from apps.ledger.coa import CLOSING_ONLY_ACCOUNT_CODES, CONTROL_ACCOUNT_CODES
from apps.ledger.models import Account, FiscalYear
from apps.reporting.reconciliation import control_reconciliation_report
from apps.treasury.allocations import (
    get_accrued_expense_open_amount,
    get_source_remaining_capacity,
)
from apps.treasury.models import (
    Allocation,
    CashMovement,
    CashTransaction,
    FinancialAccount,
    OpeningBatch,
    OpeningBatchLine,
)
from apps.treasury.services import (
    OpeningLineInput,
    allocate_amount,
    create_financial_account,
    get_financial_account_balance,
    get_invoice_open_balance,
    get_opening_balance_open_amount,
    get_party_unused_credit_1104,
    get_party_unused_debit_2101,
    get_source_remaining_capacity,
    post_cash_sale_invoice,
    post_cash_transaction,
    post_opening_balance,
    preflight_cash_transaction,
    preview_opening_balance,
    release_allocation,
    reverse_cash_transaction,
    reverse_opening_balance,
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
    return render(
        request,
        "treasury/accounts.html",
        {"business": business, "account_rows": account_rows, "account_type": account_type, "pick_turnover": pick_turnover},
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


def _parse_opening_lines_from_post(request: HttpRequest) -> list[OpeningLineInput]:
    kinds = request.POST.getlist("line_kind")
    targets = request.POST.getlist("line_target")
    party_codes = request.POST.getlist("line_party_account")
    qtys = request.POST.getlist("line_qty")
    directions = request.POST.getlist("line_direction")
    amounts = request.POST.getlist("line_amount")
    descs = request.POST.getlist("line_description")

    lines: list[OpeningLineInput] = []
    for kind, target, p_code, q_raw, direction, a_raw, desc in zip(
        kinds, targets, party_codes, qtys, directions, amounts, descs
    ):
        if not kind or not a_raw.strip():
            continue
        amount_rial = parse_rial(a_raw)
        kwargs: dict = {
            "line_kind": kind,
            "direction": direction,
            "amount_rial": amount_rial,
            "description": desc.strip(),
        }
        if kind == OpeningBatchLine.KIND_CASH_BANK:
            kwargs["financial_account"] = int(target)
        elif kind == OpeningBatchLine.KIND_PARTY:
            kwargs["party"] = int(target)
            kwargs["party_account_code"] = p_code
        elif kind == OpeningBatchLine.KIND_INVENTORY:
            kwargs["item"] = int(target)
            kwargs["qty_milli"] = parse_qty_milli(q_raw)
        elif kind == OpeningBatchLine.KIND_OTHER_ACCOUNT:
            kwargs["account"] = target
        lines.append(OpeningLineInput(**kwargs))
    return lines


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

    posted_batch = (
        OpeningBatch.objects.filter(business=business, status=OpeningBatch.STATUS_POSTED)
        .select_related("fiscal_year", "journal_entry")
        .prefetch_related("lines")
        .first()
    )
    batches = (
        OpeningBatch.objects.filter(business=business)
        .select_related("fiscal_year", "journal_entry")
        .order_by("-id")[:10]
    )

    preview = None
    error_message = ""
    default_date = format_jalali(today_tehran(), persian_digits=False)
    effective_date_jalali = request.POST.get("effective_date_jalali", default_date)

    if request.method == "POST":
        action = request.POST.get("action", "preview")
        try:
            if action == "reverse":
                batch = get_object_or_404(
                    OpeningBatch, pk=request.POST.get("batch_id"), business=business
                )
                rev_date = jalali_to_gregorian(request.POST.get("reverse_date_jalali", default_date))
                reverse_opening_balance(
                    batch=batch,
                    effective_date=rev_date,
                    reason=request.POST.get("reason", ""),
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, "سند افتتاحیه با موفقیت معکوس شد.")
                return redirect("treasury:opening_balance")

            eff_date = jalali_to_gregorian(effective_date_jalali)
            line_inputs = _parse_opening_lines_from_post(request)
            if action == "post":
                batch = post_opening_balance(
                    business=business,
                    effective_date=eff_date,
                    lines=line_inputs,
                    actor=request.user,
                    description=request.POST.get("description", "سند افتتاحیه شروع کار"),
                    ip_address=ip_addr,
                )
                messages.success(
                    request,
                    f"اطلاعات اول دوره با شماره سند {batch.journal_entry.number} ثبت قطعی شد.",
                )
                return redirect("treasury:opening_balance")

            preview = preview_opening_balance(business=business, lines=line_inputs)
        except (ValueError, ValidationError) as exc:
            error_message = exc.message if hasattr(exc, "message") else str(exc)

    open_fy = FiscalYear.objects.filter(
        business=business, status=FiscalYear.STATUS_OPEN
    ).order_by("-start_date").first()
    reconciliation = (
        control_reconciliation_report(fiscal_year=open_fy) if open_fy else None
    )

    return render(
        request,
        "treasury/opening.html",
        {
            "business": business,
            "posted_batch": posted_batch,
            "batches": batches,
            "preview": preview,
            "error_message": error_message,
            "effective_date_jalali": effective_date_jalali,
            "financial_accounts": FinancialAccount.objects.filter(business=business, is_active=True),
            "parties": Party.objects.filter(business=business, is_active=True),
            "goods_items": Item.objects.filter(business=business, item_type=Item.TYPE_GOODS, is_active=True),
            "other_accounts": Account.objects.filter(
                business=business,
                is_postable=True,
                is_active=True,
                control_dimension_type=Account.DIM_NONE,
            ).exclude(code__in=CONTROL_ACCOUNT_CODES | CLOSING_ONLY_ACCOUNT_CODES),
            "reconciliation": reconciliation,
        },
    )


def _extract_cashtx_params(data) -> dict:
    eff_date = jalali_to_gregorian(data.get("effective_date_jalali", ""))
    fa_raw = data.get("financial_account_id") or ""
    dest_raw = data.get("destination_financial_account_id") or ""
    party_raw = data.get("party_id") or ""
    contra_raw = (data.get("contra_account_code") or "").strip()
    return {
        "tx_type": data.get("tx_type", CashTransaction.TX_RECEIPT),
        "effective_date": eff_date,
        "amount_rial": parse_rial(data.get("amount_rial") or "0"),
        "fee_rial": parse_rial(data.get("fee_rial") or "0"),
        "method": data.get("method", CashTransaction.METHOD_CASH),
        "free_direction": data.get("free_direction", ""),
        "financial_account": int(fa_raw) if str(fa_raw).isdigit() else None,
        "destination_financial_account": int(dest_raw) if str(dest_raw).isdigit() else None,
        "party": int(party_raw) if str(party_raw).isdigit() else None,
        "contra_account": contra_raw or None,
    }


@login_required
@require_http_methods(["GET", "POST"])
def cash_tx_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS, resource_type="CashTransaction", ip_address=ip_addr
    )

    preflight = None
    error_message = ""
    default_date = format_jalali(today_tehran(), persian_digits=False)
    form_values = {
        "tx_type": request.POST.get("tx_type", request.GET.get("tx_type", CashTransaction.TX_RECEIPT)),
        "effective_date_jalali": request.POST.get("effective_date_jalali", default_date),
        "amount_rial": request.POST.get("amount_rial", ""),
        "fee_rial": request.POST.get("fee_rial", "0"),
        "method": request.POST.get("method", CashTransaction.METHOD_CASH),
        "free_direction": request.POST.get("free_direction", CashTransaction.FREE_OUT),
        "financial_account_id": request.POST.get("financial_account_id", ""),
        "destination_financial_account_id": request.POST.get("destination_financial_account_id", ""),
        "party_id": request.POST.get("party_id", ""),
        "contra_account_code": request.POST.get("contra_account_code", ""),
        "description": request.POST.get("description", ""),
        "idempotency_key": request.POST.get("idempotency_key", str(uuid.uuid4())),
    }

    if request.method == "POST":
        action = request.POST.get("action", "post")
        try:
            params = _extract_cashtx_params(request.POST)
            if action == "preflight":
                preflight = preflight_cash_transaction(business=business, **params)
            else:
                tx = post_cash_transaction(
                    business=business,
                    **params,
                    description=form_values["description"],
                    idempotency_key=form_values["idempotency_key"],
                    confirm_warnings=request.POST.get("confirm_warnings") in ("true", "on", "1"),
                    actor=request.user,
                    ip_address=ip_addr,
                )
                messages.success(request, f"سند دریافت و پرداخت شماره {tx.number} قطعی شد.")
                return redirect("treasury:tx_detail", tx_id=tx.pk)
        except (ValueError, ValidationError) as exc:
            error_message = exc.message if hasattr(exc, "message") else str(exc)

    tx_filter = (request.GET.get("tx_type") or "").strip()
    transactions = CashTransaction.objects.filter(business=business).select_related(
        "financial_account", "destination_financial_account", "party", "contra_account"
    )
    if tx_filter:
        transactions = transactions.filter(tx_type=tx_filter)
    transactions = transactions.order_by("-effective_date", "-id")[:100]

    contra_accounts = Account.objects.filter(
        business=business,
        is_postable=True,
        is_active=True,
        control_dimension_type=Account.DIM_NONE,
    ).exclude(code__in=CONTROL_ACCOUNT_CODES | CLOSING_ONLY_ACCOUNT_CODES).order_by("code")

    return render(
        request,
        "treasury/transactions.html",
        {
            "business": business,
            "transactions": transactions,
            "tx_filter": tx_filter,
            "tx_type_choices": CashTransaction.TX_TYPE_CHOICES,
            "form_values": form_values,
            "preflight": preflight,
            "error_message": error_message,
            "financial_accounts": FinancialAccount.objects.filter(business=business, is_active=True),
            "parties": Party.objects.filter(business=business, is_active=True).order_by("-is_system", "name"),
            "contra_accounts": contra_accounts,
        },
    )


@login_required
@require_GET
def cash_tx_preflight_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return JsonResponse({"error": "no active business"}, status=400)

    require_business_permission(
        request.user, business, PERM_POST_DOCUMENT, resource_type="CashTransaction", ip_address=extract_client_ip(request)
    )
    try:
        params = _extract_cashtx_params(request.GET)
        result = preflight_cash_transaction(business=business, **params)
    except (ValueError, ValidationError) as exc:
        result = {
            "can_post": False,
            "requires_confirm": False,
            "warnings": [],
            "blocking_errors": [exc.message if hasattr(exc, "message") else str(exc)],
        }
    if getattr(request, "htmx", False):
        return render(
            request, "treasury/partials/tx_preflight_box.html", {"preflight": result}
        )
    return JsonResponse(result)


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
@require_http_methods(["GET", "POST"])
def cash_sale_create_view(request: HttpRequest) -> HttpResponse:
    """P-03: Quick Cash/POS sale posting invoice + receipt + full allocation atomically."""
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user, business, PERM_POST_DOCUMENT, resource_type="Invoice", ip_address=ip_addr
    )
    ensure_walkin_party(business)

    error_message = ""
    default_date = format_jalali(today_tehran(), persian_digits=False)
    idempotency_key = request.POST.get("idempotency_key", str(uuid.uuid4()))

    if request.method == "POST":
        try:
            eff_date = jalali_to_gregorian(request.POST.get("effective_date_jalali", default_date))
            party_id = int(request.POST.get("party_id"))
            fa_id = int(request.POST.get("financial_account_id"))
            method = request.POST.get("method", CashTransaction.METHOD_CASH)
            inv_disc = parse_rial(request.POST.get("invoice_discount_rial") or "0")

            line_inputs = []
            for it_ref, q_raw, p_raw, d_raw in zip(
                request.POST.getlist("line_item"),
                request.POST.getlist("line_qty"),
                request.POST.getlist("line_price"),
                request.POST.getlist("line_discount"),
            ):
                if not it_ref:
                    continue
                line_inputs.append(
                    InvoiceLineInput(
                        item=int(it_ref),
                        qty_milli=parse_qty_milli(q_raw or "0"),
                        unit_price_rial=parse_rial(p_raw or "0"),
                        line_discount_rial=parse_rial(d_raw or "0"),
                    )
                )

            inv, rcpt, _ = post_cash_sale_invoice(
                business=business,
                effective_date=eff_date,
                party=party_id,
                lines=line_inputs,
                financial_account=fa_id,
                method=method,
                invoice_discount_rial=inv_disc,
                description=request.POST.get("description", ""),
                idempotency_key=idempotency_key,
                confirm_warnings=request.POST.get("confirm_warnings") in ("true", "on", "1"),
                actor=request.user,
                ip_address=ip_addr,
            )
            messages.success(
                request,
                f"فروش نقدی/کارتی: فاکتور {inv.number} و دریافت {rcpt.number} با تسویه کامل ثبت شد.",
            )
            return redirect("commerce:invoice_detail", invoice_id=inv.pk)
        except (ValueError, ValidationError) as exc:
            error_message = exc.message if hasattr(exc, "message") else str(exc)

    return render(
        request,
        "treasury/cash_sale_form.html",
        {
            "business": business,
            "default_date": default_date,
            "idempotency_key": idempotency_key,
            "error_message": error_message,
            "parties": Party.objects.filter(business=business, is_customer=True, is_active=True).order_by("-is_system", "name"),
            "items": Item.objects.filter(business=business, is_active=True).order_by("code"),
            "financial_accounts": FinancialAccount.objects.filter(business=business, is_active=True),
        },
    )


@login_required
@require_GET
def party_adjustment_list_view(request: HttpRequest) -> HttpResponse:
    from apps.treasury.models import PartyAdjustment

    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_MANUAL_JOURNAL,
        resource_type="PartyAdjustment",
        ip_address=extract_client_ip(request),
    )
    adjustments = (
        PartyAdjustment.objects.filter(business=business)
        .select_related("party", "contra_account")
        .order_by("-effective_date", "-id")
    )
    return render(
        request,
        "treasury/party_adjustments.html",
        {"business": business, "adjustments": adjustments},
    )

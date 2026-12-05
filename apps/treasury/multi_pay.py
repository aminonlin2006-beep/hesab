"""Batch 5-B: «دریافت ترکیبی / پرداخت ترکیبی» — one form, several rows (cash, card, transfer, cheque).

Every row becomes its own document (a receipt/payment through post_cash_transaction, or a cheque
through register_cheque), all in one database transaction: either every row is saved or none.
Opened from an invoice (?invoice=ID) the rows settle that invoice, oldest row first.
"""
from __future__ import annotations

import uuid
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from apps.commerce.models import Invoice, Party
from apps.commerce.previews import amount_input_text, money_text, party_balance_text
from apps.core.context_processors import get_request_business
from apps.core.form_inputs import FormInputError, form_error_message, parse_form_amount, parse_form_date, row_prefix
from apps.core.listing import fa_date, section
from apps.core.member_limits import check_financial_account_allowed, filter_financial_accounts
from apps.core.permissions import PERM_POST_DOCUMENT
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import amount_in_words, format_jalali, today_tehran
from apps.treasury.allocations import get_invoice_open_balance
from apps.treasury.cheques import register_cheque
from apps.treasury.models import Allocation, CashTransaction, Cheque, FinancialAccount
from apps.treasury.services import allocate_amount, post_cash_transaction, preflight_cash_transaction

T = CashTransaction
METHOD_CASH, METHOD_POS, METHOD_TRANSFER, METHOD_CHEQUE = "cash", "pos", "transfer", "cheque"
METHODS_IN = ((METHOD_CASH, "نقد"), (METHOD_POS, "کارت‌خوان"), (METHOD_TRANSFER, "انتقال بانکی"), (METHOD_CHEQUE, "چک"))
METHODS_OUT = ((METHOD_CASH, "نقد"), (METHOD_TRANSFER, "انتقال بانکی"), (METHOD_CHEQUE, "چک"))
ROW_FIELDS = (
    ("method", "row_method"),
    ("fa", "row_fa"),
    ("amount", "row_amount"),
    ("serial", "row_serial"),
    ("sayad", "row_sayad"),
    ("bank", "row_bank"),
    ("due", "row_due"),
)
EMPTY_ROW = {"method": METHOD_CASH, "fa": "", "amount": "", "serial": "", "sayad": "", "bank": "", "due": ""}


def _rows_from_post(post) -> list[dict[str, str]]:
    cols = {key: post.getlist(field) for key, field in ROW_FIELDS}
    count = max((len(v) for v in cols.values()), default=0)
    return [{key: (cols[key][i] if i < len(cols[key]) else "")[:120] for key, _f in ROW_FIELDS} for i in range(count)]


def _parse_rows(business, actor, direction: str, rows: list[dict[str, str]]) -> list[dict]:
    unit = business.display_currency
    methods = dict(METHODS_IN if direction == "in" else METHODS_OUT)
    parsed: list[dict] = []
    for idx, row in enumerate(rows, start=1):
        if not (row.get("amount") or "").strip():
            continue
        method = row.get("method") if row.get("method") in methods else METHOD_CASH
        amount = parse_form_amount(row["amount"], unit, label="مبلغ", row=idx)
        if amount <= 0:
            continue
        item = {"row": idx, "method": method, "method_label": methods[method], "amount": amount, "fa": None}
        needs_fa = method != METHOD_CHEQUE or direction == "out"
        if needs_fa:
            fa = None
            if str(row.get("fa") or "").isdigit():
                fa = FinancialAccount.objects.filter(business=business, pk=int(row["fa"]), is_active=True).first()
            wanted = FinancialAccount.TYPE_CASH if method == METHOD_CASH else FinancialAccount.TYPE_BANK
            if fa is None or fa.account_type != wanted:
                raise FormInputError(
                    f"{row_prefix(idx)}" + ("صندوق را انتخاب کنید." if wanted == FinancialAccount.TYPE_CASH else "حساب بانکی را انتخاب کنید.")
                )
            check_financial_account_allowed(actor, business, fa)
            item["fa"] = fa
        if method == METHOD_CHEQUE:
            if not (row.get("serial") or "").strip():
                raise FormInputError(f"{row_prefix(idx)}شمارهٔ چک را بنویسید.")
            if not (row.get("due") or "").strip():
                raise FormInputError(f"{row_prefix(idx)}تاریخ سررسید چک را بنویسید.")
            item.update({
                "serial": row["serial"].strip(),
                "sayad": (row.get("sayad") or "").strip(),
                "bank": (row.get("bank") or "").strip(),
                "due": parse_form_date(row["due"], label=f"{row_prefix(idx)}تاریخ سررسید"),
            })
        parsed.append(item)
    if not parsed:
        raise FormInputError("دست‌کم یک ردیف با مبلغ وارد کنید.")
    return parsed


def _tx_method(method: str) -> str:
    return {METHOD_POS: T.METHOD_POS, METHOD_TRANSFER: T.METHOD_BANK_TRANSFER}.get(method, T.METHOD_CASH)


def _invoice_for(business, raw) -> Invoice | None:
    if not str(raw or "").isdigit():
        return None
    return Invoice.objects.filter(
        business=business, pk=int(raw), status=Invoice.STATUS_POSTED,
        invoice_type__in=(Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE),
    ).select_related("party").first()


def _post_all(*, business, actor, direction, party_id, eff_date, description, rows, idem, invoice, confirm, ip):
    """All rows in one transaction; returns [(source_type, id, label)]."""
    created: list[tuple[str, int, str]] = []
    with transaction.atomic():
        for n, row in enumerate(rows):
            key = f"{idem}-{n}"
            if row["method"] == METHOD_CHEQUE:
                ch = register_cheque(
                    business=business,
                    kind=Cheque.KIND_RECEIVED if direction == "in" else Cheque.KIND_ISSUED,
                    party=party_id,
                    amount_rial=row["amount"],
                    serial=row["serial"],
                    sayad_id=row["sayad"],
                    bank_name=row["bank"],
                    due_date=row["due"],
                    effective_date=eff_date,
                    financial_account=row["fa"],
                    description=description,
                    idempotency_key=key,
                    actor=actor,
                    ip_address=ip,
                )
                source = Allocation.SOURCE_CHEQUE_IN if direction == "in" else Allocation.SOURCE_CHEQUE_OUT
                created.append((source, ch.id, row["amount"]))
            else:
                tx = post_cash_transaction(
                    business=business,
                    tx_type=T.TX_RECEIPT if direction == "in" else T.TX_PAYMENT,
                    effective_date=eff_date,
                    amount_rial=row["amount"],
                    method=_tx_method(row["method"]),
                    financial_account=row["fa"],
                    party=party_id,
                    description=description,
                    idempotency_key=key,
                    confirm_warnings=confirm,
                    actor=actor,
                    ip_address=ip,
                )
                created.append((Allocation.SOURCE_CASH_TX, tx.id, row["amount"]))
        if invoice is not None:
            open_left = get_invoice_open_balance(invoice)["open_balance"]
            for source_type, source_id, amount in created:
                take = min(amount, open_left)
                if take <= 0:
                    break
                allocate_amount(
                    business=business, source_type=source_type, source_id=source_id,
                    target_type=Allocation.TARGET_INVOICE, target_id=invoice.id, amount_rial=take,
                    actor=actor, ip_address=ip,
                )
                open_left -= take
    return created


@login_required
@require_http_methods(["GET", "POST"])
def multi_pay_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    ip_addr = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="CashTransaction", ip_address=ip_addr)
    data = request.POST if request.method == "POST" else request.GET
    invoice = _invoice_for(business, data.get("invoice_id") or data.get("invoice"))
    direction = data.get("direction", "in")
    if invoice is not None:
        direction = "in" if invoice.invoice_type == Invoice.TYPE_SALES else "out"
    if direction not in ("in", "out"):
        direction = "in"
    unit = business.display_currency
    fv = {
        "direction": direction,
        "party_id": str(invoice.party_id) if invoice else data.get("party_id", data.get("party", "")),
        "effective_date_jalali": data.get("effective_date_jalali", format_jalali(today_tehran(), persian_digits=True)),
        "description": data.get("description", ""),
        "idempotency_key": data.get("idempotency_key", str(uuid.uuid4())),
        "invoice_id": str(invoice.id) if invoice else "",
    }
    rows = _rows_from_post(request.POST) if request.method == "POST" else []
    if not rows:
        first = dict(EMPTY_ROW)
        if invoice is not None:
            first["amount"] = amount_input_text(get_invoice_open_balance(invoice)["open_balance"], unit)
        rows = [first]
    title = "دریافت ترکیبی" if direction == "in" else "پرداخت ترکیبی"
    sec = section("treasury")
    error_message = ""

    if request.method == "POST":
        action = request.POST.get("action", "review")
        try:
            if not str(fv["party_id"]).isdigit():
                raise FormInputError("شخص را انتخاب کنید.")
            party = Party.objects.filter(business=business, pk=int(fv["party_id"]), is_active=True).first()
            if party is None:
                raise FormInputError("شخص را انتخاب کنید.")
            eff_date = parse_form_date(fv["effective_date_jalali"])
            parsed = _parse_rows(business, request.user, direction, rows)
            if action == "post":
                done = T.objects.filter(business=business, idempotency_key=f"{fv['idempotency_key']}-0").exists() or \
                    Cheque.objects.filter(business=business, idempotency_key=f"{fv['idempotency_key']}-0").exists()
                if not done:
                    created = _post_all(
                        business=business, actor=request.user, direction=direction, party_id=party.id,
                        eff_date=eff_date, description=fv["description"], rows=parsed,
                        idem=fv["idempotency_key"], invoice=invoice,
                        confirm=request.POST.get("confirm_warnings") in ("on", "true", "1"), ip=ip_addr,
                    )
                    total = sum(amount for _s, _i, amount in created)
                    messages.success(request, f"{len(created)} ردیف به مبلغ {money_text(total, unit)} ثبت شد.")
                if invoice is not None:
                    return redirect("commerce:invoice_detail", invoice_id=invoice.id)
                return redirect(reverse("reporting:parties") + "?" + urlencode({"section": "statement", "party_id": party.id}))
            if action == "review":
                warnings: list[str] = []
                blocking: list[str] = []
                for row in parsed:
                    if row["method"] == METHOD_CHEQUE:
                        continue
                    pf = preflight_cash_transaction(
                        business=business, tx_type=T.TX_RECEIPT if direction == "in" else T.TX_PAYMENT,
                        effective_date=eff_date, amount_rial=row["amount"], method=_tx_method(row["method"]),
                        financial_account=row["fa"], party=party.id,
                    )
                    warnings += [f"{row_prefix(row['row'])}{w}" for w in pf["warnings"]]
                    blocking += [f"{row_prefix(row['row'])}{e}" for e in pf["blocking_errors"]]
                total = sum(r["amount"] for r in parsed)
                review_rows = [{
                    "label": r["method_label"] + (f" — چک {r['serial']}" if r["method"] == METHOD_CHEQUE else ""),
                    "where": r["fa"].name if r["fa"] else (r["bank"] or ""),
                    "due": fa_date(r["due"]) if r.get("due") else "",
                    "amount": money_text(r["amount"], unit),
                } for r in parsed]
                open_balance = get_invoice_open_balance(invoice)["open_balance"] if invoice else None
                return render(request, "treasury/multi_pay_review.html", {
                    "business": business, "form_values": fv, "rows": rows, "section": sec, "title": title,
                    "party": party, "invoice": invoice, "review_rows": review_rows,
                    "total_text": money_text(total, unit), "total_words": amount_in_words(total, unit),
                    "open_text": money_text(open_balance, unit) if open_balance is not None else "",
                    "over_invoice": open_balance is not None and total > open_balance,
                    "party_balance": party_balance_text(business, party.id, unit),
                    "warnings": warnings, "blocking": blocking,
                    "row_fields": ROW_FIELDS,
                })
        except (ValueError, TypeError, ValidationError) as exc:
            error_message = form_error_message(exc)

    selected_party = Party.objects.filter(business=business, pk=int(fv["party_id"])).first() if str(fv["party_id"]).isdigit() else None
    accounts = filter_financial_accounts(
        FinancialAccount.objects.filter(business=business, is_active=True), request.user, business
    ).order_by("account_type", "name")
    return render(request, "treasury/multi_pay_form.html", {
        "business": business,
        "form_values": fv,
        "rows": rows,
        "methods": METHODS_IN if direction == "in" else METHODS_OUT,
        "cash_accounts": [a for a in accounts if a.account_type == FinancialAccount.TYPE_CASH],
        "bank_accounts": [a for a in accounts if a.account_type == FinancialAccount.TYPE_BANK],
        "section": sec,
        "title": title,
        "invoice": invoice,
        "invoice_open_text": money_text(get_invoice_open_balance(invoice)["open_balance"], unit) if invoice else "",
        "selected_party": selected_party,
        "unit_label": "تومان" if unit == "toman" else "ریال",
        "error_message": error_message,
    })

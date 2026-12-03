"""Read-only previews for the invoice form (Phase 5b): line amounts, totals, party balance.

Nothing here writes to the database. Totals come from the existing
preflight_invoice service so the browser never calculates money.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Sum

from apps.commerce.models import Invoice, Party
from apps.commerce.services import InvoiceLineInput, preflight_invoice
from apps.core.form_inputs import (
    FormInputError,
    form_error_message,
    parse_form_amount,
    parse_form_date,
    parse_form_id,
    parse_form_qty,
    row_prefix,
)
from apps.core.types import amount_in_words, format_money, multiply_qty_price_rial

_FA_SEPARATORS = str.maketrans({",": "٬", ".": "٫"})


def money_text(rials: int, unit: str) -> str:
    return format_money(int(rials), display_unit=unit, persian_digits=True).translate(_FA_SEPARATORS)


def party_ledger_balance(business, party_id: int) -> int:
    """Current balance of a party on 1104 + 2101 (debit − credit), all finalized entries except P-20.

    Positive = the party owes the business (بدهکار), negative = the business owes the party (بستانکار).
    Same scope as invariant 4 of check_integrity.
    """
    from apps.ledger.models import Account, JournalEntry, JournalLine

    totals = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
            account__code__in=("1104", "2101"),
            dimension_type=Account.DIM_PARTY,
            dimension_id=party_id,
        )
        .exclude(journal_entry__rule_code="P-20")
        .aggregate(d=Sum("debit"), c=Sum("credit"))
    )
    return int(totals["d"] or 0) - int(totals["c"] or 0)


def party_balance_text(business, party_id: int, unit: str) -> str:
    balance = party_ledger_balance(business, party_id)
    if balance == 0:
        return "مانده: تسویه"
    side = "بدهکار" if balance > 0 else "بستانکار"
    return f"مانده: {money_text(abs(balance), unit)} {side}"


def invoice_form_preview(*, business, post, rows: list[dict[str, str]], unit: str) -> dict[str, Any]:
    """Per-row net amounts and server totals for the half-filled invoice form."""
    result: dict[str, Any] = {"lines": [], "errors": [], "party_balance": "", "totals": None}
    line_inputs: list[InvoiceLineInput] = []
    subtotal = 0
    for idx, row in enumerate(rows, start=1):
        entry = {"net": "", "error": ""}
        if row["item"] or row["expense"]:
            try:
                qty = parse_form_qty(row["qty"], row=idx)
                price = parse_form_amount(row["price"], unit, label="قیمت واحد", row=idx)
                discount = parse_form_amount(row["discount"], unit, label="تخفیف ردیف", row=idx)
                net = multiply_qty_price_rial(qty, price) - discount
                entry["net"] = money_text(net, unit)
                subtotal += net
                line_inputs.append(
                    InvoiceLineInput(
                        item=parse_form_id(row["item"], missing_message=f"{row_prefix(idx)}کالا نامعتبر است.") if row["item"] else None,
                        expense_account=row["expense"] or None,
                        qty_milli=qty,
                        unit_price_rial=price,
                        line_discount_rial=discount,
                    )
                )
            except (FormInputError, ValueError, TypeError) as exc:
                entry["error"] = form_error_message(exc)
        result["lines"].append(entry)

    party_id = None
    raw_party = (post.get("party_id") or "").strip()
    if raw_party.isdigit() and Party.objects.filter(business=business, pk=int(raw_party)).exists():
        party_id = int(raw_party)
        result["party_balance"] = party_balance_text(business, party_id, unit)

    try:
        inv_disc = parse_form_amount(post.get("invoice_discount"), unit, label="تخفیف کل فاکتور")
        direct_cost = parse_form_amount(post.get("direct_cost"), unit, label="هزینهٔ مستقیم خرید")
    except FormInputError as exc:
        result["errors"].append(form_error_message(exc))
        return result

    totals: dict[str, Any] = {
        "subtotal": money_text(subtotal, unit),
        "invoice_discount": money_text(inv_disc, unit) if inv_disc else "",
        "direct_cost": money_text(direct_cost, unit) if direct_cost else "",
        "net_total": "",
        "words": "",
        "hint": "",
    }
    invoice_type = post.get("invoice_type")
    if invoice_type not in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE):
        invoice_type = Invoice.TYPE_SALES
    if party_id is None:
        totals["hint"] = "برای محاسبهٔ مبلغ قابل پرداخت، شخص را انتخاب کنید."
    elif not line_inputs:
        totals["hint"] = "هنوز ردیف کاملی وارد نشده است."
    else:
        try:
            eff_date = parse_form_date(post.get("effective_date_jalali"))
        except FormInputError as exc:
            totals["hint"] = form_error_message(exc)
        else:
            preflight = preflight_invoice(
                business=business,
                invoice_type=invoice_type,
                effective_date=eff_date,
                party=party_id,
                lines=line_inputs,
                invoice_discount_rial=inv_disc,
                direct_cost_rial=direct_cost,
            )
            net_total = (preflight.get("summary") or {}).get("net_total_rial")
            if net_total is None:
                totals["hint"] = "؛ ".join(preflight.get("blocking_errors") or []) or "جمع فاکتور محاسبه نشد."
            else:
                totals["net_total"] = money_text(net_total, unit)
                totals["words"] = amount_in_words(net_total, unit)
    result["totals"] = totals
    return result


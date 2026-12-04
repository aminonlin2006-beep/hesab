"""Section 12-2: a person's statement with one running balance and, optionally, full detail.

Built on party_statement_report (the same events and order); this module only adds:
  * one running balance (1104 + 2101, debit − credit): positive = he owes us (بدهکار),
    negative = we owe him (بستانکار);
  * for invoices: their lines (item, quantity + unit, unit price, discount, amount);
  * for receipts/payments: the cash/bank account and what they settled.
Nothing here changes the financial logic.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from apps.commerce.models import Invoice, InvoiceLine
from apps.core.types import amount_in_words, to_persian_digits
from apps.treasury.models import Allocation, CashTransaction


def balance_side(amount: int) -> str:
    if amount > 0:
        return "بد"
    if amount < 0:
        return "بس"
    return "—"


def _settlement_label(al: Allocation, invoices: dict[int, Invoice], txs: dict[int, CashTransaction]) -> str:
    if al.target_type == Allocation.TARGET_INVOICE and al.target_id in invoices:
        inv = invoices[al.target_id]
        return f"{inv.get_invoice_type_display()} {to_persian_digits(inv.number or '')}".strip()
    if al.target_type in (Allocation.TARGET_ACCRUED_EXPENSE, Allocation.TARGET_REFUND) and al.target_id in txs:
        tx = txs[al.target_id]
        return f"{tx.get_tx_type_display()} {to_persian_digits(tx.number or '')}".strip()
    return al.get_target_type_display()


def enrich_statement(statement: dict[str, Any], *, business, detail: bool) -> dict[str, Any]:
    """Return a copy of party_statement_report's result with balance/side and optional detail."""
    rows = [dict(r) for r in statement["rows"]]
    total_debit = sum(r["debit"] for r in rows)
    total_credit = sum(r["credit"] for r in rows)
    for r in rows:
        bal = r["running_ar"] - r["running_ap"]
        r["balance"] = abs(bal)
        r["balance_sign"] = bal
        r["side"] = balance_side(bal)
        r["lines"] = []
        r["fund"] = ""
        r["settlements"] = []

    if detail and rows:
        inv_ids = {r["doc_id"] for r in rows if r["doc_type"] == "invoice"}
        tx_ids = {r["doc_id"] for r in rows if r["doc_type"] == "cash_tx"}
        lines_by_inv: dict[int, list[InvoiceLine]] = defaultdict(list)
        for ln in (
            InvoiceLine.objects.filter(invoice_id__in=inv_ids)
            .select_related("item", "expense_account")
            .order_by("invoice_id", "line_no", "id")
        ):
            lines_by_inv[ln.invoice_id].append(ln)
        txs = {
            tx.id: tx
            for tx in CashTransaction.objects.filter(id__in=tx_ids).select_related("financial_account")
        }
        allocs_by_tx: dict[int, list[Allocation]] = defaultdict(list)
        for al in Allocation.objects.filter(
            business=business,
            source_type=Allocation.SOURCE_CASH_TX,
            source_id__in=tx_ids,
            status=Allocation.STATUS_ACTIVE,
        ).order_by("id"):
            allocs_by_tx[al.source_id].append(al)
        target_inv_ids = {
            al.target_id for als in allocs_by_tx.values() for al in als if al.target_type == Allocation.TARGET_INVOICE
        }
        target_tx_ids = {
            al.target_id
            for als in allocs_by_tx.values()
            for al in als
            if al.target_type in (Allocation.TARGET_ACCRUED_EXPENSE, Allocation.TARGET_REFUND)
        }
        target_invs = {i.id: i for i in Invoice.objects.filter(id__in=target_inv_ids).only("id", "invoice_type", "number")}
        target_txs = {t.id: t for t in CashTransaction.objects.filter(id__in=target_tx_ids).only("id", "tx_type", "number")}

        for r in rows:
            if r["doc_type"] == "invoice":
                r["lines"] = [
                    {
                        "name": ln.item.name if ln.item_id else (ln.expense_account.name if ln.expense_account_id else ln.description),
                        "qty_milli": ln.display_qty_milli,
                        "unit": ln.display_unit,
                        "unit_price_rial": ln.display_unit_price_rial,
                        "discount_rial": ln.line_discount_rial + ln.allocated_invoice_discount_rial,
                        "amount_rial": ln.net_amount_rial,
                    }
                    for ln in lines_by_inv.get(r["doc_id"], [])
                ]
            elif r["doc_type"] == "cash_tx" and r["doc_id"] in txs:
                tx = txs[r["doc_id"]]
                if tx.financial_account_id:
                    r["fund"] = f"{tx.financial_account.name} ({tx.get_method_display()})"
                r["settlements"] = [
                    {"label": _settlement_label(al, target_invs, target_txs), "amount_rial": al.amount_rial}
                    for al in allocs_by_tx.get(tx.id, [])
                ]

    opening = statement["opening_ar"] - statement["opening_ap"]
    ending = statement["ending_ar"] - statement["ending_ap"]
    unit = business.display_currency
    return {
        **statement,
        "rows": rows,
        "detail": detail,
        "total_debit": total_debit,
        "total_credit": total_credit,
        "opening_balance": abs(opening),
        "opening_side": balance_side(opening),
        "ending_balance": abs(ending),
        "ending_sign": ending,
        "ending_side": balance_side(ending),
        "ending_words": amount_in_words(abs(ending), unit) if ending else "",
    }

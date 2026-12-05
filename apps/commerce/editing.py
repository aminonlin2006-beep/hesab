"""Section 12-B: «ویرایش» of posted invoices and receipts/payments.

Posted documents stay immutable (DB triggers). Editing is the professional equivalent done in
one atomic step when the corrected document is saved:

    1. settlements on the old document are released (and remembered),
    2. the old document is reversed on its own date (it disappears from every report),
    3. the corrected document is posted (an invoice keeps a link to the one it replaces),
    4. the remembered settlements are applied again to the new document, up to what fits.

If anything fails, nothing changes. The user only sees «ویرایش» and a prefilled form.
"""

from __future__ import annotations

from typing import Any, Callable

from django.core.exceptions import ValidationError
from django.db import transaction

from apps.commerce.models import Invoice
from apps.core.types import format_jalali, format_qty_milli, to_persian_digits

EDIT_REASON = "ویرایش سند (جایگزین با سند اصلاح‌شده)"
DELETE_REASON = "حذف توسط کاربر"

SHIP_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("driver_name", "نام راننده", "text"),
    ("driver_phone", "موبایل راننده", "tel"),
    ("vehicle", "نوع ماشین", "text"),
    ("plate", "پلاک", "text"),
    ("destination", "مقصد", "text"),
    ("note", "توضیح حمل", "text"),
)


def shipping_from_values(values: dict[str, str]) -> dict[str, str]:
    """Non-empty shipping fields from form values named ship_<key> (trimmed, max 120 chars)."""
    from apps.core.types import normalize_digits

    out: dict[str, str] = {}
    for key, _label, _kind in SHIP_FIELDS:
        val = (values.get(f"ship_{key}") or "").strip()[:120]
        if key == "driver_phone":
            val = normalize_digits(val)
        if val:
            out[key] = val
    return out


def shipping_rows(shipping: dict | None) -> list[tuple[str, str]]:
    """(label, value) pairs for display and print, in a fixed order."""
    shipping = shipping or {}
    return [(label, str(shipping[key])) for key, label, _ in SHIP_FIELDS if shipping.get(key)]


# ---------------------------------------------------------------- invoices
def invoice_edit_block_reason(inv: Invoice) -> str:
    """Why this invoice cannot be edited ("" = it can)."""
    if inv.status != Invoice.STATUS_POSTED:
        return "فقط فاکتور ثبت‌شده و حذف‌نشده ویرایش می‌شود."
    if inv.invoice_type not in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE):
        return "برگشتی‌ها ویرایش نمی‌شوند؛ آن را حذف و دوباره ثبت کنید."
    if Invoice.objects.filter(
        reference_invoice_id=inv.id, status=Invoice.STATUS_POSTED
    ).exists():
        return "برای این فاکتور برگشت ثبت شده است؛ اول برگشت را حذف کنید."
    return ""


def invoice_form_prefill(inv: Invoice, unit: str) -> tuple[dict[str, str], list[dict[str, str]]]:
    """Form values and rows of the invoice form, filled from an existing invoice."""
    from apps.commerce.previews import amount_input_text

    values = {
        "invoice_type": inv.invoice_type,
        "effective_date_jalali": format_jalali(inv.effective_date, persian_digits=True),
        "party_id": str(inv.party_id),
        "invoice_discount": amount_input_text(inv.invoice_discount_rial, unit) if inv.invoice_discount_rial else "",
        "direct_cost": amount_input_text(inv.direct_cost_rial, unit) if inv.direct_cost_rial else "",
        "description": inv.description,
        "replaces_id": str(inv.id),
        # Batch 5-C3: same warehouse (when it is still active).
        "warehouse_id": str(inv.warehouse_id) if inv.warehouse_id and inv.warehouse.is_active else "",
    }
    for key, _label, _kind in SHIP_FIELDS:
        values[f"ship_{key}"] = str((inv.shipping or {}).get(key, ""))
    rows = []
    for ln in inv.lines.select_related("item", "expense_account").order_by("line_no", "id"):
        rows.append(
            {
                "item": str(ln.item_id or ""),
                "expense": ln.expense_account.code if ln.expense_account_id else "",
                "unit": ln.display_unit if ln.uses_alt_unit else "",
                "qty": to_persian_digits(format_qty_milli(ln.display_qty_milli, persian_digits=False).replace(",", "")),
                "price": amount_input_text(ln.display_unit_price_rial, unit),
                "discount": amount_input_text(ln.line_discount_rial, unit) if ln.line_discount_rial else "",
                "description": ln.description,
            }
        )
    return values, rows


def replace_invoice(
    *,
    original: Invoice,
    post_new: Callable[[], Invoice],
    actor,
    ip_address: str | None = None,
) -> Invoice:
    """Reverse `original` and post its corrected version atomically; settlements move along."""
    from apps.commerce.services import reverse_invoice
    from apps.treasury.models import Allocation
    from apps.treasury.services import allocate_amount, release_allocation

    with transaction.atomic():
        locked = Invoice.objects.select_for_update().get(pk=original.pk)
        reason = invoice_edit_block_reason(locked)
        if reason:
            raise ValidationError(reason)
        moved: list[tuple[str, int, int]] = []
        for al in Allocation.objects.filter(
            business_id=locked.business_id,
            target_type=Allocation.TARGET_INVOICE,
            target_id=locked.id,
            status=Allocation.STATUS_ACTIVE,
        ).order_by("id"):
            moved.append((al.source_type, al.source_id, al.amount_rial))
            release_allocation(allocation=al, reason=EDIT_REASON, actor=actor, ip_address=ip_address)
        locked.refresh_from_db()
        reverse_invoice(
            invoice=locked,
            effective_date=locked.effective_date,
            reason=EDIT_REASON,
            actor=actor,
            confirm_warnings=True,
            ip_address=ip_address,
        )
        new_inv = post_new()
        _reapply(moved, "invoice", new_inv.id, new_inv.business, actor, ip_address, allocate_amount)
        return new_inv


def invoice_delete_block_reason(inv: Invoice) -> str:
    """Why this invoice cannot be deleted ("" = it can)."""
    if inv.status != Invoice.STATUS_POSTED:
        return "فقط فاکتور ثبت‌شده حذف می‌شود."
    if Invoice.objects.filter(reference_invoice_id=inv.id, status=Invoice.STATUS_POSTED).exists():
        return "برای این فاکتور برگشت ثبت شده است؛ اول برگشت را حذف کنید."
    return ""


def delete_invoice(*, invoice: Invoice, actor, reason: str = "", ip_address: str | None = None) -> Invoice:
    """«حذف»: free its settlements, then reverse it with its own date (batch 3).

    The freed receipts/payments become open again; with auto-settlement on they move to the
    person's other open invoices right after commit (apps.treasury.autosettle).
    """
    from apps.commerce.services import reverse_invoice
    from apps.treasury.models import Allocation
    from apps.treasury.services import release_allocation

    with transaction.atomic():
        locked = Invoice.objects.select_for_update().get(pk=invoice.pk)
        block = invoice_delete_block_reason(locked)
        if block:
            raise ValidationError(block)
        for al in Allocation.objects.filter(
            business_id=locked.business_id,
            target_type=Allocation.TARGET_INVOICE,
            target_id=locked.id,
            status=Allocation.STATUS_ACTIVE,
        ).order_by("id"):
            release_allocation(allocation=al, reason=DELETE_REASON, actor=actor, ip_address=ip_address)
        locked.refresh_from_db()
        reverse_invoice(
            invoice=locked,
            effective_date=locked.effective_date,
            reason=(reason or "").strip() or DELETE_REASON,
            actor=actor,
            confirm_warnings=True,
            ip_address=ip_address,
        )
        locked.refresh_from_db()
        return locked


def copy_prefill(inv: Invoice, unit: str) -> tuple[dict[str, str], list[dict[str, str]]]:
    """«کپی فاکتور» / «بازگردانی»: the form filled from `inv`, saved as a brand-new invoice."""
    values, rows = invoice_form_prefill(inv, unit)
    values.pop("replaces_id", None)
    return values, rows


def _reapply(moved, target_type, target_id, business, actor, ip_address, allocate_amount) -> None:
    """Apply remembered settlements again, each capped by what still fits on both sides."""
    from apps.treasury.allocations import get_invoice_open_balance, get_source_remaining_capacity

    for source_type, source_id, amount in moved:
        cap, _party, _side = get_source_remaining_capacity(business, source_type, source_id)
        if target_type == "invoice":
            open_amount = get_invoice_open_balance(Invoice.objects.get(pk=target_id))["open_balance"]
        else:
            open_amount = amount
        take = min(amount, cap, open_amount)
        if take > 0:
            allocate_amount(
                business=business,
                source_type=source_type,
                source_id=source_id,
                target_type=target_type,
                target_id=target_id,
                amount_rial=take,
                actor=actor,
                ip_address=ip_address,
            )


# ---------------------------------------------------------------- receipts / payments
def cash_tx_edit_block_reason(tx) -> str:
    from apps.treasury.models import Allocation, CashTransaction

    if tx.status != CashTransaction.STATUS_POSTED:
        return "فقط سند ثبت‌شده و معکوس‌نشده ویرایش می‌شود."
    if tx.tx_type == CashTransaction.TX_EXPENSE_ACCRUED and Allocation.objects.filter(
        business_id=tx.business_id,
        target_type=Allocation.TARGET_ACCRUED_EXPENSE,
        target_id=tx.id,
        status=Allocation.STATUS_ACTIVE,
    ).exists():
        return "بابت این هزینه پرداختی تسویه شده است؛ اول آن پرداخت را ویرایش یا معکوس کنید."
    return ""


def cash_tx_form_prefill(tx, unit: str) -> dict[str, str]:
    from apps.commerce.previews import amount_input_text

    return {
        "tx_type": tx.tx_type,
        "effective_date_jalali": format_jalali(tx.effective_date, persian_digits=True),
        "amount": amount_input_text(tx.amount_rial, unit),
        "fee": amount_input_text(tx.fee_rial, unit) if tx.fee_rial else "",
        "method": tx.method,
        "free_direction": tx.free_direction or "",
        "financial_account_id": str(tx.financial_account_id or ""),
        "destination_financial_account_id": str(tx.destination_financial_account_id or ""),
        "party_id": str(tx.party_id or ""),
        "contra_account_code": tx.contra_account.code if tx.contra_account_id else "",
        "description": tx.description,
        "replaces_id": str(tx.id),
    }


def replace_cash_tx(*, original, post_new: Callable[[], Any], actor, ip_address: str | None = None):
    """Reverse a receipt/payment and post its corrected version atomically; settlements move along."""
    from apps.treasury.models import Allocation, CashTransaction
    from apps.treasury.services import allocate_amount, reverse_cash_transaction

    with transaction.atomic():
        locked = CashTransaction.objects.select_for_update().get(pk=original.pk)
        reason = cash_tx_edit_block_reason(locked)
        if reason:
            raise ValidationError(reason)
        targets = [
            (al.target_type, al.target_id, al.amount_rial)
            for al in Allocation.objects.filter(
                business_id=locked.business_id,
                source_type=Allocation.SOURCE_CASH_TX,
                source_id=locked.id,
                status=Allocation.STATUS_ACTIVE,
            ).order_by("id")
            if al.target_type in (Allocation.TARGET_INVOICE, Allocation.TARGET_OPENING_BALANCE, Allocation.TARGET_ACCRUED_EXPENSE)
        ]
        reverse_cash_transaction(
            tx=locked,
            effective_date=locked.effective_date,
            reason=EDIT_REASON,
            actor=actor,
            confirm_warnings=True,
            ip_address=ip_address,
        )
        new_tx = post_new()
        if new_tx.party_id == locked.party_id and new_tx.tx_type == locked.tx_type:
            _reapply_targets(targets, new_tx, actor, ip_address, allocate_amount)
        return new_tx


def _reapply_targets(targets, new_tx, actor, ip_address, allocate_amount) -> None:
    from apps.treasury.allocations import (
        get_accrued_expense_open_amount,
        get_invoice_open_balance,
        get_opening_balance_open_amount,
        get_source_remaining_capacity,
    )
    from apps.commerce.models import OpeningPartyBalance
    from apps.treasury.models import Allocation, CashTransaction

    for target_type, target_id, _old_amount in targets:
        cap, _party, _side = get_source_remaining_capacity(new_tx.business, Allocation.SOURCE_CASH_TX, new_tx.id)
        if target_type == Allocation.TARGET_INVOICE:
            open_amount = get_invoice_open_balance(Invoice.objects.get(pk=target_id))["open_balance"]
        elif target_type == Allocation.TARGET_OPENING_BALANCE:
            open_amount = get_opening_balance_open_amount(OpeningPartyBalance.objects.get(pk=target_id))
        else:
            open_amount = get_accrued_expense_open_amount(CashTransaction.objects.get(pk=target_id))
        # The corrected document settles the same items, as far as its new amount reaches.
        take = min(cap, open_amount)
        if take > 0:
            allocate_amount(
                business=new_tx.business,
                source_type=Allocation.SOURCE_CASH_TX,
                source_id=new_tx.id,
                target_type=target_type,
                target_id=target_id,
                amount_rial=take,
                actor=actor,
                ip_address=ip_address,
            )

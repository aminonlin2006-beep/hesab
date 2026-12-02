"""Two-way Allocation, open balance, party credit/debit capacity, and FIFO suggestion helpers."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.commerce.models import Invoice, OpeningPartyBalance, Party
from apps.core.models import AuditEvent, Business, User
from apps.core.permissions import PERM_POST_DOCUMENT
from apps.core.services import record_audit_event, require_business_permission
from apps.treasury.models import Allocation, CashTransaction


def ensure_no_active_allocations_on_invoice(invoice: Invoice) -> None:
    """Pre-reverse hook registered in TreasuryConfig.ready() to enforce Section 5.4 / T-14."""
    has_active = Allocation.objects.filter(
        business_id=invoice.business_id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=invoice.id,
        status=Allocation.STATUS_ACTIVE,
    ).exists()
    if has_active:
        raise ValidationError(
            "این فاکتور دارای تخصیص فعال است؛ ابتدا تخصیص‌های آن را آزاد کنید."
        )


def get_invoice_open_balance(invoice: Invoice) -> dict[str, Any]:
    """Compute open balance and dynamic settlement status for an Invoice (Section 12)."""
    posted_returns = int(
        Invoice.objects.filter(
            business_id=invoice.business_id,
            reference_invoice=invoice,
            status=Invoice.STATUS_POSTED,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    active_allocs = int(
        Allocation.objects.filter(
            business_id=invoice.business_id,
            target_type=Allocation.TARGET_INVOICE,
            target_id=invoice.id,
            status=Allocation.STATUS_ACTIVE,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    effective_net = max(0, invoice.net_total_rial - posted_returns)
    open_balance = max(0, invoice.net_total_rial - posted_returns - active_allocs)

    if invoice.status != Invoice.STATUS_POSTED:
        settlement_status = invoice.status
    elif open_balance == 0:
        settlement_status = "settled"
    elif active_allocs > 0 or posted_returns > 0:
        settlement_status = "partially_paid"
    else:
        settlement_status = "open"

    return {
        "effective_net": effective_net,
        "posted_returns": posted_returns,
        "active_allocations": active_allocs,
        "open_balance": open_balance,
        "settlement_status": settlement_status,
    }


def get_opening_balance_open_amount(opb: OpeningPartyBalance) -> int:
    """Return remaining unsettleable open amount on an OpeningPartyBalance."""
    if opb.status != OpeningPartyBalance.STATUS_POSTED:
        return 0
    active_allocs = int(
        Allocation.objects.filter(
            business_id=opb.business_id,
            target_type=Allocation.TARGET_OPENING_BALANCE,
            target_id=opb.id,
            status=Allocation.STATUS_ACTIVE,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    return max(0, opb.amount_rial - active_allocs)


def get_party_unused_credit_1104(business: Business, party: Party) -> int:
    """Actual unused credit balance on 1104 for a customer (strict cap for P-22)."""
    opb_qs = OpeningPartyBalance.objects.filter(
        business=business,
        party=party,
        account_code=OpeningPartyBalance.ACC_AR,
        status=OpeningPartyBalance.STATUS_POSTED,
    )
    opb_dr = int(
        opb_qs.filter(direction=OpeningPartyBalance.DIR_DEBIT).aggregate(s=Sum("amount_rial"))["s"] or 0
    )
    opb_cr = int(
        opb_qs.filter(direction=OpeningPartyBalance.DIR_CREDIT).aggregate(s=Sum("amount_rial"))["s"] or 0
    )
    sales_total = int(
        Invoice.objects.filter(
            business=business,
            party=party,
            invoice_type=Invoice.TYPE_SALES,
            status=Invoice.STATUS_POSTED,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    sales_ret_total = int(
        Invoice.objects.filter(
            business=business,
            party=party,
            invoice_type=Invoice.TYPE_SALES_RETURN,
            status=Invoice.STATUS_POSTED,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    receipts_total = int(
        CashTransaction.objects.filter(
            business=business,
            party=party,
            tx_type=CashTransaction.TX_RECEIPT,
            status=CashTransaction.STATUS_POSTED,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    refunds_total = int(
        CashTransaction.objects.filter(
            business=business,
            party=party,
            tx_type=CashTransaction.TX_CUSTOMER_REFUND,
            status=CashTransaction.STATUS_POSTED,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    total_credits = opb_cr + receipts_total + sales_ret_total
    total_debits = opb_dr + sales_total + refunds_total
    return max(0, total_credits - total_debits)


def get_party_unused_debit_2101(business: Business, party: Party) -> int:
    """Actual unused debit balance on 2101 for a vendor (strict cap for P-23)."""
    opb_qs = OpeningPartyBalance.objects.filter(
        business=business,
        party=party,
        account_code=OpeningPartyBalance.ACC_AP,
        status=OpeningPartyBalance.STATUS_POSTED,
    )
    opb_dr = int(
        opb_qs.filter(direction=OpeningPartyBalance.DIR_DEBIT).aggregate(s=Sum("amount_rial"))["s"] or 0
    )
    opb_cr = int(
        opb_qs.filter(direction=OpeningPartyBalance.DIR_CREDIT).aggregate(s=Sum("amount_rial"))["s"] or 0
    )
    purch_total = int(
        Invoice.objects.filter(
            business=business,
            party=party,
            invoice_type=Invoice.TYPE_PURCHASE,
            status=Invoice.STATUS_POSTED,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    purch_ret_total = int(
        Invoice.objects.filter(
            business=business,
            party=party,
            invoice_type=Invoice.TYPE_PURCHASE_RETURN,
            status=Invoice.STATUS_POSTED,
        ).aggregate(s=Sum("net_total_rial"))["s"]
        or 0
    )
    accrued_total = int(
        CashTransaction.objects.filter(
            business=business,
            party=party,
            tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
            status=CashTransaction.STATUS_POSTED,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    payments_total = int(
        CashTransaction.objects.filter(
            business=business,
            party=party,
            tx_type=CashTransaction.TX_PAYMENT,
            status=CashTransaction.STATUS_POSTED,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    vendor_refunds_total = int(
        CashTransaction.objects.filter(
            business=business,
            party=party,
            tx_type=CashTransaction.TX_VENDOR_REFUND,
            status=CashTransaction.STATUS_POSTED,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    total_debits = opb_dr + payments_total + purch_ret_total
    total_credits = opb_cr + purch_total + accrued_total + vendor_refunds_total
    return max(0, total_debits - total_credits)


def get_source_remaining_capacity(
    business: Business, source_type: str, source_id: int
) -> tuple[int, Party, str]:
    """Return (remaining_capacity_rial, party, side['customer'|'vendor'])."""
    if source_type == Allocation.SOURCE_CASH_TX:
        tx = CashTransaction.objects.select_related("party").filter(
            business=business, pk=source_id, status=CashTransaction.STATUS_POSTED
        ).first()
        if tx is None or tx.party is None:
            raise ValidationError("تراکنش مبدأ قطعی با طرف‌حساب یافت نشد.")
        if tx.tx_type not in (CashTransaction.TX_RECEIPT, CashTransaction.TX_PAYMENT):
            raise ValidationError("فقط دریافت یا پرداخت قابل تخصیص است.")
        used = int(
            Allocation.objects.filter(
                business=business,
                source_type=Allocation.SOURCE_CASH_TX,
                source_id=tx.id,
                status=Allocation.STATUS_ACTIVE,
            ).aggregate(s=Sum("amount_rial"))["s"]
            or 0
        )
        side = "customer" if tx.tx_type == CashTransaction.TX_RECEIPT else "vendor"
        return max(0, tx.amount_rial - used), tx.party, side

    if source_type == Allocation.SOURCE_RETURN_CREDIT:
        ret_inv = Invoice.objects.select_related("party", "reference_invoice").filter(
            business=business, pk=source_id, status=Invoice.STATUS_POSTED
        ).first()
        if ret_inv is None or ret_inv.invoice_type not in (
            Invoice.TYPE_SALES_RETURN,
            Invoice.TYPE_PURCHASE_RETURN,
        ):
            raise ValidationError("فاکتور برگشت قطعی یافت نشد.")
        orig_inv = ret_inv.reference_invoice
        total_returns = int(
            Invoice.objects.filter(
                business=business,
                reference_invoice=orig_inv,
                status=Invoice.STATUS_POSTED,
            ).aggregate(s=Sum("net_total_rial"))["s"]
            or 0
        )
        active_allocs = int(
            Allocation.objects.filter(
                business=business,
                target_type=Allocation.TARGET_INVOICE,
                target_id=orig_inv.id,
                status=Allocation.STATUS_ACTIVE,
            ).aggregate(s=Sum("amount_rial"))["s"]
            or 0
        )
        excess_pool = max(0, active_allocs + total_returns - orig_inv.net_total_rial)
        credit_cap = min(ret_inv.net_total_rial, excess_pool)
        used = int(
            Allocation.objects.filter(
                business=business,
                source_type=Allocation.SOURCE_RETURN_CREDIT,
                source_id=ret_inv.id,
                status=Allocation.STATUS_ACTIVE,
            ).aggregate(s=Sum("amount_rial"))["s"]
            or 0
        )
        side = "customer" if ret_inv.invoice_type == Invoice.TYPE_SALES_RETURN else "vendor"
        return max(0, credit_cap - used), ret_inv.party, side

    raise ValidationError("نوع مبدأ تخصیص نامعتبر است.")


def allocate_amount(
    *,
    business: Business,
    source_type: str,
    source_id: int,
    target_type: str,
    target_id: int,
    amount_rial: int,
    actor: User,
    ip_address: str | None = None,
) -> Allocation:
    """Create an active two-way Allocation enforcing source capacity and target open balance."""
    require_business_permission(
        actor,
        business,
        PERM_POST_DOCUMENT,
        resource_type="Allocation",
        ip_address=ip_address,
        action_label="allocate_amount",
    )

    if isinstance(amount_rial, (float, bool)) or not isinstance(amount_rial, int):
        raise TypeError("amount_rial must be integer Rials")
    if amount_rial <= 0:
        raise ValidationError("مبلغ تخصیص باید بزرگ‌تر از صفر باشد.")

    with transaction.atomic():
        if source_type == Allocation.SOURCE_CASH_TX:
            CashTransaction.objects.select_for_update().filter(
                business=business, pk=source_id
            ).first()
        elif source_type == Allocation.SOURCE_RETURN_CREDIT:
            Invoice.objects.select_for_update().filter(
                business=business, pk=source_id
            ).first()

        cap, source_party, side = get_source_remaining_capacity(
            business, source_type, source_id
        )
        if amount_rial > cap:
            raise ValidationError(
                f"مبلغ تخصیص ({amount_rial}) از مانده قابل تخصیص مبدأ ({cap}) بیشتر است."
            )

        if target_type == Allocation.TARGET_INVOICE:
            target_inv = Invoice.objects.select_for_update().filter(
                business=business, pk=target_id, status=Invoice.STATUS_POSTED
            ).first()
            if target_inv is None:
                raise ValidationError("فاکتور مقصد قطعی یافت نشد.")
            expected_type = Invoice.TYPE_SALES if side == "customer" else Invoice.TYPE_PURCHASE
            if target_inv.invoice_type != expected_type:
                raise ValidationError("نوع فاکتور مقصد با جهت تخصیص همخوان نیست.")
            if target_inv.party_id != source_party.id:
                raise ValidationError("طرف‌حساب مبدأ و مقصد تخصیص باید یکسان باشد.")
            open_bal = get_invoice_open_balance(target_inv)["open_balance"]
            if amount_rial > open_bal:
                raise ValidationError(
                    f"مبلغ تخصیص ({amount_rial}) از مانده باز فاکتور ({open_bal}) بیشتر است."
                )

        elif target_type == Allocation.TARGET_OPENING_BALANCE:
            opb = OpeningPartyBalance.objects.select_for_update().filter(
                business=business, pk=target_id, status=OpeningPartyBalance.STATUS_POSTED
            ).first()
            if opb is None:
                raise ValidationError("مانده افتتاحیه طرف‌حساب یافت نشد.")
            if opb.party_id != source_party.id:
                raise ValidationError("طرف‌حساب مبدأ و مقصد تخصیص باید یکسان باشد.")
            if side == "customer" and not (
                opb.account_code == OpeningPartyBalance.ACC_AR
                and opb.direction == OpeningPartyBalance.DIR_DEBIT
            ):
                raise ValidationError("برای دریافت از مشتری فقط مانده افتتاحیه بدهکار ۱۱٠۴ قابل تسویه است.")
            if side == "vendor" and not (
                opb.account_code == OpeningPartyBalance.ACC_AP
                and opb.direction == OpeningPartyBalance.DIR_CREDIT
            ):
                raise ValidationError("برای پرداخت به فروشنده فقط مانده افتتاحیه بستانکار ۲۱٠۱ قابل تسویه است.")
            open_bal = get_opening_balance_open_amount(opb)
            if amount_rial > open_bal:
                raise ValidationError(
                    f"مبلغ تخصیص ({amount_rial}) از مانده باز افتتاحیه ({open_bal}) بیشتر است."
                )

        elif target_type == Allocation.TARGET_REFUND:
            refund_tx = CashTransaction.objects.select_for_update().filter(
                business=business, pk=target_id, status=CashTransaction.STATUS_POSTED
            ).first()
            if refund_tx is None or refund_tx.party_id != source_party.id:
                raise ValidationError("سند استرداد مقصد یافت نشد.")
            expected_tx = (
                CashTransaction.TX_CUSTOMER_REFUND
                if side == "customer"
                else CashTransaction.TX_VENDOR_REFUND
            )
            if refund_tx.tx_type != expected_tx:
                raise ValidationError("نوع سند استرداد با مبدأ همخوان نیست.")
            already_refund_alloc = int(
                Allocation.objects.filter(
                    business=business,
                    target_type=Allocation.TARGET_REFUND,
                    target_id=refund_tx.id,
                    status=Allocation.STATUS_ACTIVE,
                ).aggregate(s=Sum("amount_rial"))["s"]
                or 0
            )
            if amount_rial > refund_tx.amount_rial - already_refund_alloc:
                raise ValidationError("مبلغ تخصیص از مانده سند استرداد بیشتر است.")
        else:
            raise ValidationError("نوع مقصد تخصیص نامعتبر است.")

        alloc = Allocation.objects.create(
            business=business,
            source_type=source_type,
            source_id=source_id,
            target_type=target_type,
            target_id=target_id,
            amount_rial=amount_rial,
            status=Allocation.STATUS_ACTIVE,
            created_by=actor,
        )
        record_audit_event(
            event_type="allocation_created",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="Allocation",
            resource_id=str(alloc.pk),
            details={
                "source_type": source_type,
                "source_id": source_id,
                "target_type": target_type,
                "target_id": target_id,
                "amount_rial": amount_rial,
            },
            ip_address=ip_address,
        )
    return alloc


def release_allocation(
    *,
    allocation: Allocation,
    reason: str,
    actor: User,
    ip_address: str | None = None,
) -> Allocation:
    """Release an active Allocation without deleting it."""
    require_business_permission(
        actor,
        allocation.business,
        PERM_POST_DOCUMENT,
        resource_type="Allocation",
        resource_id=str(allocation.pk),
        ip_address=ip_address,
        action_label="release_allocation",
    )
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValidationError("ذکر دلیل آزادسازی تخصیص الزامی است.")

    with transaction.atomic():
        locked = Allocation.objects.select_for_update().get(pk=allocation.pk)
        if locked.status != Allocation.STATUS_ACTIVE:
            raise ValidationError("این تخصیص پیش‌تر آزاد شده است.")
        locked.status = Allocation.STATUS_RELEASED
        locked.released_at = timezone.now()
        locked.release_reason = clean_reason
        locked.save(update_fields=["status", "released_at", "release_reason"])

        record_audit_event(
            event_type="allocation_released",
            status=AuditEvent.STATUS_SUCCESS,
            business=locked.business,
            actor=actor,
            resource_type="Allocation",
            resource_id=str(locked.pk),
            details={"reason": clean_reason, "amount_rial": locked.amount_rial},
            ip_address=ip_address,
        )

    allocation.refresh_from_db()
    return allocation


def suggest_fifo_allocations(
    *,
    business: Business,
    party: Party,
    side: str,
    available_amount: int,
) -> list[dict[str, Any]]:
    """Read-only FIFO allocation preview across open OpeningPartyBalance and open Invoices."""
    if available_amount <= 0:
        return []

    candidates: list[tuple[Any, int, str, int, int, str]] = []
    if side == "customer":
        for opb in OpeningPartyBalance.objects.filter(
            business=business,
            party=party,
            account_code=OpeningPartyBalance.ACC_AR,
            direction=OpeningPartyBalance.DIR_DEBIT,
            status=OpeningPartyBalance.STATUS_POSTED,
        ).order_by("effective_date", "id"):
            rem = get_opening_balance_open_amount(opb)
            if rem > 0:
                candidates.append(
                    (opb.effective_date, opb.id, Allocation.TARGET_OPENING_BALANCE, opb.id, rem, "مانده افتتاحیه بدهکار")
                )
        for inv in Invoice.objects.filter(
            business=business,
            party=party,
            invoice_type=Invoice.TYPE_SALES,
            status=Invoice.STATUS_POSTED,
        ).order_by("effective_date", "id"):
            rem = get_invoice_open_balance(inv)["open_balance"]
            if rem > 0:
                candidates.append(
                    (inv.effective_date, inv.id, Allocation.TARGET_INVOICE, inv.id, rem, f"فاکتور فروش {inv.number}")
                )
    else:
        for opb in OpeningPartyBalance.objects.filter(
            business=business,
            party=party,
            account_code=OpeningPartyBalance.ACC_AP,
            direction=OpeningPartyBalance.DIR_CREDIT,
            status=OpeningPartyBalance.STATUS_POSTED,
        ).order_by("effective_date", "id"):
            rem = get_opening_balance_open_amount(opb)
            if rem > 0:
                candidates.append(
                    (opb.effective_date, opb.id, Allocation.TARGET_OPENING_BALANCE, opb.id, rem, "مانده افتتاحیه بستانکار")
                )
        for inv in Invoice.objects.filter(
            business=business,
            party=party,
            invoice_type=Invoice.TYPE_PURCHASE,
            status=Invoice.STATUS_POSTED,
        ).order_by("effective_date", "id"):
            rem = get_invoice_open_balance(inv)["open_balance"]
            if rem > 0:
                candidates.append(
                    (inv.effective_date, inv.id, Allocation.TARGET_INVOICE, inv.id, rem, f"فاکتور خرید {inv.number}")
                )

    candidates.sort(key=lambda c: (c[0], c[1]))
    rem_budget = available_amount
    suggestions: list[dict[str, Any]] = []
    for eff_date, _, t_type, t_id, open_amt, label in candidates:
        if rem_budget <= 0:
            break
        take = min(rem_budget, open_amt)
        suggestions.append(
            {
                "target_type": t_type,
                "target_id": t_id,
                "effective_date": eff_date,
                "label": label,
                "open_balance": open_amt,
                "suggested_amount": take,
            }
        )
        rem_budget -= take
    return suggestions

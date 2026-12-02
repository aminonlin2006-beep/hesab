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
from apps.treasury.models import Allocation, CashTransaction, PartyAdjustment


def ensure_no_active_allocations_on_invoice(invoice: Invoice) -> None:
    """Pre-reverse hook registered in TreasuryConfig.ready() to enforce Section 5.4 / T-14 & Fix-07."""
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
    if invoice.invoice_type in (Invoice.TYPE_SALES_RETURN, Invoice.TYPE_PURCHASE_RETURN):
        has_other_alloc = (
            Allocation.objects.filter(
                business_id=invoice.business_id,
                source_type=Allocation.SOURCE_RETURN_CREDIT,
                source_id=invoice.id,
                status=Allocation.STATUS_ACTIVE,
            )
            .exclude(
                target_type=Allocation.TARGET_INVOICE,
                target_id=invoice.reference_invoice_id,
            )
            .exists()
        )
        if has_other_alloc:
            raise ValidationError("ابتدا تخصیص اعتبار این برگشت را آزاد کنید.")


def auto_allocate_return(
    return_invoice: Invoice, actor: User, ip_address: str | None = None
) -> Allocation | None:
    """Fix-07: Create a real Allocation from a posted return invoice to its reference invoice."""
    orig_inv = return_invoice.reference_invoice
    if orig_inv is None or return_invoice.net_total_rial <= 0:
        return None
    open_bal = get_invoice_open_balance(orig_inv)["open_balance"]
    amt = min(return_invoice.net_total_rial, open_bal)
    if amt <= 0:
        return None
    return Allocation.objects.create(
        business=return_invoice.business,
        source_type=Allocation.SOURCE_RETURN_CREDIT,
        source_id=return_invoice.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=orig_inv.id,
        amount_rial=amt,
        status=Allocation.STATUS_ACTIVE,
        created_by=actor,
    )


def release_return_self_allocation(
    return_invoice: Invoice, actor: User, reason: str
) -> None:
    """Fix-07: Release auto-allocation to reference_invoice when reversing a return invoice."""
    now = timezone.now()
    Allocation.objects.filter(
        business=return_invoice.business,
        source_type=Allocation.SOURCE_RETURN_CREDIT,
        source_id=return_invoice.id,
        target_type=Allocation.TARGET_INVOICE,
        target_id=return_invoice.reference_invoice_id,
        status=Allocation.STATUS_ACTIVE,
    ).update(
        status=Allocation.STATUS_RELEASED,
        released_at=now,
        release_reason=f"معکوس فاکتور برگشت: {reason}",
    )


def get_invoice_open_balance(invoice: Invoice) -> dict[str, Any]:
    """Compute open balance and dynamic settlement status from active Allocations (Fix-07)."""
    active_allocs = int(
        Allocation.objects.filter(
            business_id=invoice.business_id,
            target_type=Allocation.TARGET_INVOICE,
            target_id=invoice.id,
            status=Allocation.STATUS_ACTIVE,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    open_balance = max(0, invoice.net_total_rial - active_allocs)

    if invoice.status != Invoice.STATUS_POSTED:
        settlement_status = invoice.status
    elif open_balance == 0:
        settlement_status = "settled"
    elif active_allocs > 0:
        settlement_status = "partially_paid"
    else:
        settlement_status = "open"

    return {
        "effective_net": invoice.net_total_rial,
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


def get_accrued_expense_open_amount(tx: CashTransaction) -> int:
    """Return remaining unsettled open amount on an accrued expense (P-11) CashTransaction (Fix-08)."""
    if tx.status != CashTransaction.STATUS_POSTED or tx.tx_type != CashTransaction.TX_EXPENSE_ACCRUED:
        return 0
    active_allocs = int(
        Allocation.objects.filter(
            business_id=tx.business_id,
            target_type=Allocation.TARGET_ACCRUED_EXPENSE,
            target_id=tx.id,
            status=Allocation.STATUS_ACTIVE,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    return max(0, tx.amount_rial - active_allocs)


def get_party_adjustment_open_amount(adj: PartyAdjustment) -> int:
    """Return remaining unsettled open amount on an increasing PartyAdjustment (Fix-09)."""
    if adj.status != PartyAdjustment.STATUS_POSTED or adj.direction != PartyAdjustment.DIR_INCREASE:
        return 0
    active_allocs = int(
        Allocation.objects.filter(
            business_id=adj.business_id,
            target_type=Allocation.TARGET_PARTY_ADJUSTMENT,
            target_id=adj.id,
            status=Allocation.STATUS_ACTIVE,
        ).aggregate(s=Sum("amount_rial"))["s"]
        or 0
    )
    return max(0, adj.amount_rial - active_allocs)


def list_party_credit_sources(
    business: Business, party: Party, side: str
) -> list[dict[str, Any]]:
    """Return FIFO-ordered list of credit sources with remaining_capacity > 0 for (party, side)."""
    sources: list[dict[str, Any]] = []
    if side == "customer":
        tx_type = CashTransaction.TX_RECEIPT
        inv_type = Invoice.TYPE_SALES_RETURN
        opb_acc = OpeningPartyBalance.ACC_AR
        opb_dir = OpeningPartyBalance.DIR_CREDIT
        adj_acc = PartyAdjustment.ACCOUNT_AR
    else:
        tx_type = CashTransaction.TX_PAYMENT
        inv_type = Invoice.TYPE_PURCHASE_RETURN
        opb_acc = OpeningPartyBalance.ACC_AP
        opb_dir = OpeningPartyBalance.DIR_DEBIT
        adj_acc = PartyAdjustment.ACCOUNT_AP

    for tx in CashTransaction.objects.filter(
        business=business, party=party, tx_type=tx_type, status=CashTransaction.STATUS_POSTED
    ).order_by("effective_date", "id"):
        cap, _, _ = get_source_remaining_capacity(business, Allocation.SOURCE_CASH_TX, tx.id)
        if cap > 0:
            sources.append(
                {
                    "effective_date": tx.effective_date,
                    "source_type": Allocation.SOURCE_CASH_TX,
                    "source_id": tx.id,
                    "remaining_capacity": cap,
                    "label": f"{tx.get_tx_type_display()} {tx.number}",
                }
            )

    for ret_inv in Invoice.objects.filter(
        business=business, party=party, invoice_type=inv_type, status=Invoice.STATUS_POSTED
    ).order_by("effective_date", "id"):
        cap, _, _ = get_source_remaining_capacity(business, Allocation.SOURCE_RETURN_CREDIT, ret_inv.id)
        if cap > 0:
            sources.append(
                {
                    "effective_date": ret_inv.effective_date,
                    "source_type": Allocation.SOURCE_RETURN_CREDIT,
                    "source_id": ret_inv.id,
                    "remaining_capacity": cap,
                    "label": f"{ret_inv.get_invoice_type_display()} {ret_inv.number}",
                }
            )

    for opb in OpeningPartyBalance.objects.filter(
        business=business,
        party=party,
        account_code=opb_acc,
        direction=opb_dir,
        status=OpeningPartyBalance.STATUS_POSTED,
    ).order_by("effective_date", "id"):
        cap, _, _ = get_source_remaining_capacity(
            business, Allocation.SOURCE_OPENING_BALANCE_CREDIT, opb.id
        )
        if cap > 0:
            sources.append(
                {
                    "effective_date": opb.effective_date,
                    "source_type": Allocation.SOURCE_OPENING_BALANCE_CREDIT,
                    "source_id": opb.id,
                    "remaining_capacity": cap,
                    "label": f"مانده افتتاحیه بستانکار/پیش‌پرداخت #{opb.id}",
                }
            )

    for adj in PartyAdjustment.objects.filter(
        business=business,
        party=party,
        account_code=adj_acc,
        direction=PartyAdjustment.DIR_DECREASE,
        status=PartyAdjustment.STATUS_POSTED,
    ).order_by("effective_date", "id"):
        cap, _, _ = get_source_remaining_capacity(
            business, Allocation.SOURCE_PARTY_ADJUSTMENT, adj.id
        )
        if cap > 0:
            sources.append(
                {
                    "effective_date": adj.effective_date,
                    "source_type": Allocation.SOURCE_PARTY_ADJUSTMENT,
                    "source_id": adj.id,
                    "remaining_capacity": cap,
                    "label": f"سند تعدیل طرف‌حساب {adj.number}",
                }
            )

    sources.sort(key=lambda s: (s["effective_date"], s["source_type"], s["source_id"]))
    return sources


def get_party_unused_credit_1104(business: Business, party: Party) -> int:
    """Fix-08: Sum remaining capacity across all 1104 credit sources for a customer."""
    return sum(
        s["remaining_capacity"]
        for s in list_party_credit_sources(business, party, "customer")
    )


def get_party_unused_debit_2101(business: Business, party: Party) -> int:
    """Fix-08: Sum remaining capacity across all 2101 debit sources for a vendor."""
    return sum(
        s["remaining_capacity"]
        for s in list_party_credit_sources(business, party, "vendor")
    )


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
        return max(0, ret_inv.net_total_rial - used), ret_inv.party, side

    if source_type == Allocation.SOURCE_OPENING_BALANCE_CREDIT:
        opb = OpeningPartyBalance.objects.select_related("party").filter(
            business=business, pk=source_id, status=OpeningPartyBalance.STATUS_POSTED
        ).first()
        if opb is None:
            raise ValidationError("مانده افتتاحیه مبدأ یافت نشد.")
        if opb.account_code == OpeningPartyBalance.ACC_AR and opb.direction == OpeningPartyBalance.DIR_CREDIT:
            side = "customer"
        elif opb.account_code == OpeningPartyBalance.ACC_AP and opb.direction == OpeningPartyBalance.DIR_DEBIT:
            side = "vendor"
        else:
            raise ValidationError("این مانده افتتاحیه به‌عنوان مبدأ اعتبار قابل تخصیص نیست.")
        used = int(
            Allocation.objects.filter(
                business=business,
                source_type=Allocation.SOURCE_OPENING_BALANCE_CREDIT,
                source_id=opb.id,
                status=Allocation.STATUS_ACTIVE,
            ).aggregate(s=Sum("amount_rial"))["s"]
            or 0
        )
        return max(0, opb.amount_rial - used), opb.party, side

    if source_type == Allocation.SOURCE_PARTY_ADJUSTMENT:
        adj = PartyAdjustment.objects.select_related("party").filter(
            business=business, pk=source_id, status=PartyAdjustment.STATUS_POSTED
        ).first()
        if adj is None or adj.direction != PartyAdjustment.DIR_DECREASE:
            raise ValidationError("سند تعدیل مبدأ معتبر یافت نشد.")
        used = int(
            Allocation.objects.filter(
                business=business,
                source_type=Allocation.SOURCE_PARTY_ADJUSTMENT,
                source_id=adj.id,
                status=Allocation.STATUS_ACTIVE,
            ).aggregate(s=Sum("amount_rial"))["s"]
            or 0
        )
        side = "customer" if adj.account_code == PartyAdjustment.ACCOUNT_AR else "vendor"
        return max(0, adj.amount_rial - used), adj.party, side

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
        elif source_type == Allocation.SOURCE_OPENING_BALANCE_CREDIT:
            OpeningPartyBalance.objects.select_for_update().filter(
                business=business, pk=source_id
            ).first()
        elif source_type == Allocation.SOURCE_PARTY_ADJUSTMENT:
            PartyAdjustment.objects.select_for_update().filter(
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
        elif target_type == Allocation.TARGET_ACCRUED_EXPENSE:
            accrued_tx = CashTransaction.objects.select_for_update().filter(
                business=business,
                pk=target_id,
                tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
                status=CashTransaction.STATUS_POSTED,
            ).first()
            if accrued_tx is None or accrued_tx.party_id != source_party.id:
                raise ValidationError("سند هزینه معوق مقصد یافت نشد.")
            if side != "vendor":
                raise ValidationError("تسویه هزینه معوق فقط برای سمت فروشنده مجاز است.")
            open_bal = get_accrued_expense_open_amount(accrued_tx)
            if amount_rial > open_bal:
                raise ValidationError(
                    f"مبلغ تخصیص ({amount_rial}) از مانده باز هزینه معوق ({open_bal}) بیشتر است."
                )
        elif target_type == Allocation.TARGET_PARTY_ADJUSTMENT:
            adj = PartyAdjustment.objects.select_for_update().filter(
                business=business,
                pk=target_id,
                direction=PartyAdjustment.DIR_INCREASE,
                status=PartyAdjustment.STATUS_POSTED,
            ).first()
            if adj is None or adj.party_id != source_party.id:
                raise ValidationError("سند تعدیل مقصد یافت نشد.")
            expected_acc = (
                PartyAdjustment.ACCOUNT_AR if side == "customer" else PartyAdjustment.ACCOUNT_AP
            )
            if adj.account_code != expected_acc:
                raise ValidationError("حساب سند تعدیل با جهت تخصیص همخوان نیست.")
            open_bal = get_party_adjustment_open_amount(adj)
            if amount_rial > open_bal:
                raise ValidationError(
                    f"مبلغ تخصیص ({amount_rial}) از مانده باز سند تعدیل ({open_bal}) بیشتر است."
                )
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
        for accrued_tx in CashTransaction.objects.filter(
            business=business,
            party=party,
            tx_type=CashTransaction.TX_EXPENSE_ACCRUED,
            status=CashTransaction.STATUS_POSTED,
        ).order_by("effective_date", "id"):
            rem = get_accrued_expense_open_amount(accrued_tx)
            if rem > 0:
                candidates.append(
                    (
                        accrued_tx.effective_date,
                        accrued_tx.id,
                        Allocation.TARGET_ACCRUED_EXPENSE,
                        accrued_tx.id,
                        rem,
                        f"هزینه معوق (P-11) {accrued_tx.number}",
                    )
                )

    target_adj_acc = (
        PartyAdjustment.ACCOUNT_AR if side == "customer" else PartyAdjustment.ACCOUNT_AP
    )
    for adj in PartyAdjustment.objects.filter(
        business=business,
        party=party,
        account_code=target_adj_acc,
        direction=PartyAdjustment.DIR_INCREASE,
        status=PartyAdjustment.STATUS_POSTED,
    ).order_by("effective_date", "id"):
        rem = get_party_adjustment_open_amount(adj)
        if rem > 0:
            candidates.append(
                (
                    adj.effective_date,
                    adj.id,
                    Allocation.TARGET_PARTY_ADJUSTMENT,
                    adj.id,
                    rem,
                    f"سند تعدیل طرف‌حساب {adj.number}",
                )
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

"""Batch 5-C3: several warehouses — helpers to pick one, warehouse management, and the transfer slip.

A transfer takes stock out of one warehouse at its moving-average cost (no negative stock allowed
there) and puts the same quantity and value into the other. The item's total value stays the same,
so no journal entry is needed (check_integrity sees the "stock_transfer_*" movements cancel out).
Moving stock into a warehouse where that item is below zero is refused, because covering a
provisional cost needs a revaluation entry that belongs to a purchase, not to a transfer.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Sum

from apps.core.locking import acquire_posting_locks
from apps.core.member_limits import allowed_warehouse_ids, check_warehouse_allowed
from apps.core.models import AuditEvent, Business, DocumentCounter, User
from apps.core.permissions import PERM_ADD_ACCOUNT, PERM_POST_DOCUMENT, PERM_REVERSE_DOCUMENT
from apps.core.services import record_audit_event, require_business_permission
from apps.inventory.models import Item, StockBalance, StockMovement, StockTransfer, StockTransferLine, Warehouse
from apps.inventory.services import (
    ensure_default_warehouse,
    lock_stock_balances_for_items,
    record_inbound_stock,
    record_outbound_stock,
    reverse_stock_movements_for_source,
)
from apps.inventory.source_types import SRC_STOCK_TRANSFER_IN, SRC_STOCK_TRANSFER_OUT
from apps.ledger.models import FiscalYear
from apps.ledger.services import verify_source_parity

SOURCE_OUT = SRC_STOCK_TRANSFER_OUT
SOURCE_IN = SRC_STOCK_TRANSFER_IN


# --------------------------------------------------------------------------- picking a warehouse
def active_warehouses(business: Business, user=None) -> list[Warehouse]:
    """Active warehouses (default first), limited to the member's allowed ones."""
    ensure_default_warehouse(business)
    qs = Warehouse.objects.filter(business=business, is_active=True).order_by("-is_default", "name")
    allowed = allowed_warehouse_ids(user, business) if user is not None else None
    if allowed is not None:
        qs = qs.filter(pk__in=allowed)
    return list(qs)


def pick_warehouse(business: Business, raw, user=None) -> Warehouse:
    """The warehouse chosen on a form (id); empty = the default one (or the member's first allowed one)."""
    if raw not in (None, "") and str(raw).strip().isdigit():
        wh = Warehouse.objects.filter(business=business, pk=int(str(raw).strip()), is_active=True).first()
        if wh is None:
            raise ValidationError("انبار انتخاب‌شده پیدا نشد یا غیرفعال است.")
    else:
        choices = active_warehouses(business, user) if user is not None else []
        wh = choices[0] if choices else ensure_default_warehouse(business)
    if user is not None:
        check_warehouse_allowed(user, business, wh)
    return wh


def warehouse_values(business: Business) -> dict[int, tuple[int, int]]:
    """{warehouse_id: (number of items in stock, total value)}."""
    rows = (
        StockBalance.objects.filter(business=business)
        .exclude(qty_milli=0)
        .values("warehouse_id")
        .annotate(n=Count("id"), v=Sum("value_rial"))
    )
    return {row["warehouse_id"]: (int(row["n"]), int(row["v"] or 0)) for row in rows}


# --------------------------------------------------------------------------- managing warehouses
def save_warehouse(*, business: Business, actor: User, name: str, warehouse: Warehouse | None = None,
                   is_active: bool = True, make_default: bool = False, ip_address: str | None = None) -> Warehouse:
    require_business_permission(actor, business, PERM_ADD_ACCOUNT, resource_type="Warehouse",
                                ip_address=ip_address, action_label="save_warehouse")
    clean = " ".join((name or "").split())[:100]
    if not clean:
        raise ValidationError("نام انبار را بنویسید.")
    dup = Warehouse.objects.filter(business=business, name=clean)
    if warehouse is not None:
        dup = dup.exclude(pk=warehouse.pk)
    if dup.exists():
        raise ValidationError("انباری با همین نام هست.")
    with transaction.atomic():
        ensure_default_warehouse(business)
        if warehouse is None:
            warehouse = Warehouse.objects.create(business=business, name=clean, is_active=True, is_default=False)
            event = "warehouse_created"
        else:
            if warehouse.business_id != business.id:
                raise ValidationError("انبار پیدا نشد.")
            if not is_active:
                if warehouse.is_default:
                    raise ValidationError("انبار پیش‌فرض را نمی‌شود غیرفعال کرد؛ اول انبار دیگری را پیش‌فرض کنید.")
                if StockBalance.objects.filter(business=business, warehouse=warehouse).exclude(qty_milli=0).exists():
                    raise ValidationError("این انبار هنوز کالا دارد؛ اول کالاها را به انبار دیگری منتقل کنید.")
            warehouse.name = clean
            warehouse.is_active = is_active
            warehouse.save(update_fields=["name", "is_active"])
            event = "warehouse_updated"
        if make_default and not warehouse.is_default:
            if not warehouse.is_active:
                raise ValidationError("انبار غیرفعال نمی‌تواند پیش‌فرض باشد.")
            Warehouse.objects.filter(business=business, is_default=True).update(is_default=False)
            warehouse.is_default = True
            warehouse.save(update_fields=["is_default"])
        record_audit_event(event_type=event, status=AuditEvent.STATUS_SUCCESS, business=business, actor=actor,
                           resource_type="Warehouse", resource_id=str(warehouse.pk),
                           details={"name": clean, "active": warehouse.is_active, "default": warehouse.is_default},
                           ip_address=ip_address)
    return warehouse


# --------------------------------------------------------------------------- transfer slip
@dataclass(frozen=True)
class TransferLineInput:
    item: Item | int
    qty_milli: int


def _open_fy(business: Business, day: datetime.date) -> FiscalYear:
    if business.lock_date is not None and day <= business.lock_date:
        raise ValidationError("این تاریخ در بازهٔ قفل‌شده است.")
    fy = FiscalYear.objects.filter(business=business, start_date__lte=day, end_date__gte=day).first()
    if fy is None or fy.status != FiscalYear.STATUS_OPEN:
        raise ValidationError("سال مالی باز برای این تاریخ پیدا نشد.")
    return fy


def post_stock_transfer(
    *,
    business: Business,
    from_warehouse: Warehouse,
    to_warehouse: Warehouse,
    effective_date: datetime.date,
    lines: list[TransferLineInput],
    actor: User,
    description: str = "",
    idempotency_key: str | None = None,
    ip_address: str | None = None,
) -> StockTransfer:
    require_business_permission(actor, business, PERM_POST_DOCUMENT, resource_type="StockTransfer",
                                ip_address=ip_address, action_label="post_stock_transfer")
    clean_idem = (idempotency_key or "").strip() or None
    if clean_idem:
        done = StockTransfer.objects.filter(business=business, idempotency_key=clean_idem).first()
        if done is not None:
            # Review 2026-12-13 (T-11): same key, other content -> error.
            wanted = sorted(
                (ln.item.pk if isinstance(ln.item, Item) else int(ln.item), int(ln.qty_milli)) for ln in lines
            )
            stored = sorted(done.lines.values_list("item_id", "qty_milli"))
            if (
                done.from_warehouse_id != getattr(from_warehouse, "pk", None)
                or done.to_warehouse_id != getattr(to_warehouse, "pk", None)
                or done.effective_date != effective_date
                or wanted != stored
            ):
                raise ValidationError("کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.")
            return done
    try:
        for wh in (from_warehouse, to_warehouse):
            if wh is None or wh.business_id != business.id or not wh.is_active:
                raise ValidationError("انبار مبدأ و مقصد را انتخاب کنید.")
            check_warehouse_allowed(actor, business, wh)
        if from_warehouse.pk == to_warehouse.pk:
            raise ValidationError("انبار مبدأ و مقصد نباید یکی باشند.")
        items: list[tuple[Item, int]] = []
        seen: set[int] = set()
        for idx, ln in enumerate(lines, start=1):
            it = ln.item if isinstance(ln.item, Item) else Item.objects.filter(business=business, pk=ln.item).first()
            if it is None or it.business_id != business.id:
                raise ValidationError(f"ردیف {idx}: کالا پیدا نشد.")
            if it.item_type != Item.TYPE_GOODS:
                raise ValidationError(f"ردیف {idx}: «{it.name}» خدمت است و موجودی ندارد.")
            if it.id in seen:
                raise ValidationError(f"ردیف {idx}: «{it.name}» دو بار آمده است؛ تعدادها را در یک ردیف جمع کنید.")
            if isinstance(ln.qty_milli, (float, bool)) or not isinstance(ln.qty_milli, int) or ln.qty_milli <= 0:
                raise ValidationError(f"ردیف {idx}: تعداد باید بیشتر از صفر باشد.")
            seen.add(it.id)
            items.append((it, ln.qty_milli))
        if not items:
            raise ValidationError("دست‌کم یک کالا برای انتقال وارد کنید.")
        fy = _open_fy(business, effective_date)

        with transaction.atomic():
            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=fy.id,
                stock_items=[(it.id, wh.id) for it, _q in items for wh in (from_warehouse, to_warehouse)],
            )
            goods = [it for it, _q in items]
            bal_from = lock_stock_balances_for_items(business=business, warehouse=from_warehouse, items=goods)
            bal_to = lock_stock_balances_for_items(business=business, warehouse=to_warehouse, items=goods)
            for it, qty in items:
                if bal_from[it.id].qty_milli < qty:
                    raise ValidationError(f"موجودی «{it.name}» در «{from_warehouse.name}» کافی نیست.")
                if bal_to[it.id].qty_milli < 0:
                    raise ValidationError(
                        f"موجودی «{it.name}» در «{to_warehouse.name}» منفی است؛ اول آن را با خرید یا شمارش درست کنید."
                    )
            transfer = StockTransfer.objects.create(
                business=business, fiscal_year=fy, effective_date=effective_date,
                from_warehouse=from_warehouse, to_warehouse=to_warehouse,
                description=(description or "").strip()[:255], idempotency_key=clean_idem, created_by=actor,
            )
            for line_no, (it, qty) in enumerate(items, start=1):
                out = record_outbound_stock(
                    bal=bal_from[it.id], item=it, warehouse=from_warehouse, effective_date=effective_date,
                    qty_milli=qty, source_type=SOURCE_OUT, source_id=transfer.id, source_line_id=line_no,
                    force_block=True,
                )
                if out.journal_lines() or out.is_provisional:
                    raise ValidationError(f"انتقال «{it.name}» به سند حسابداری نیاز پیدا کرد؛ این انتقال ممکن نیست.")
                inbound = record_inbound_stock(
                    bal=bal_to[it.id], item=it, warehouse=to_warehouse, effective_date=effective_date,
                    qty_milli=qty, value_rial=out.cost_rial, source_type=SOURCE_IN, source_id=transfer.id,
                    source_line_id=line_no,
                )
                if inbound.p17_journal_lines or inbound.reval_movement is not None:
                    raise ValidationError(f"انتقال «{it.name}» به سند حسابداری نیاز پیدا کرد؛ این انتقال ممکن نیست.")
                StockTransferLine.objects.create(transfer=transfer, line_no=line_no, item=it, qty_milli=qty,
                                                 value_rial=out.cost_rial)
            transfer.number = DocumentCounter.next_number(business.id, "stock_transfer", fy.id)
            transfer.save(update_fields=["number"])
            verify_source_parity(business, "stock_transfer", transfer.id)
            record_audit_event(
                event_type="stock_transfer_posted", status=AuditEvent.STATUS_SUCCESS, business=business,
                actor=actor, resource_type="StockTransfer", resource_id=str(transfer.pk),
                details={"number": transfer.number, "from": from_warehouse.name, "to": to_warehouse.name,
                         "lines": len(items)},
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(event_type="stock_transfer_rejected", status=AuditEvent.STATUS_REJECTED,
                           business=business, actor=actor, resource_type="StockTransfer",
                           details={"error": str(exc)}, ip_address=ip_address)
        raise
    return transfer


def reverse_stock_transfer(*, transfer: StockTransfer, effective_date: datetime.date, actor: User,
                           reason: str = "", ip_address: str | None = None) -> StockTransfer:
    business = transfer.business
    require_business_permission(actor, business, PERM_REVERSE_DOCUMENT, resource_type="StockTransfer",
                                resource_id=str(transfer.pk), ip_address=ip_address,
                                action_label="reverse_stock_transfer")
    try:
        if effective_date < transfer.effective_date:
            effective_date = transfer.effective_date
        _open_fy(business, effective_date)
        lines = list(transfer.lines.select_related("item"))
        goods = [ln.item for ln in lines]
        with transaction.atomic():
            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=transfer.fiscal_year_id,
                stock_items=[(it.id, wh_id) for it in goods
                             for wh_id in (transfer.from_warehouse_id, transfer.to_warehouse_id)],
            )
            locked = StockTransfer.objects.select_for_update(of=("self",)).select_related(
                "from_warehouse", "to_warehouse").get(pk=transfer.pk)
            if locked.status != StockTransfer.STATUS_POSTED:
                raise ValidationError("این انتقال پیش‌تر حذف شده است.")
            bal_to = lock_stock_balances_for_items(business=business, warehouse=locked.to_warehouse, items=goods)
            reverse_stock_movements_for_source(
                business=business, warehouse=locked.to_warehouse, effective_date=effective_date,
                source_type=SOURCE_IN, source_id=locked.id, bal_map=bal_to, items=goods,
            )
            bal_from = lock_stock_balances_for_items(business=business, warehouse=locked.from_warehouse, items=goods)
            reverse_stock_movements_for_source(
                business=business, warehouse=locked.from_warehouse, effective_date=effective_date,
                source_type=SOURCE_OUT, source_id=locked.id, bal_map=bal_from, items=goods,
            )
            locked.status = StockTransfer.STATUS_REVERSED
            locked.reversal_date = effective_date
            locked.save(update_fields=["status", "reversal_date"])
            verify_source_parity(business, "stock_transfer", locked.id)
            record_audit_event(event_type="stock_transfer_reversed", status=AuditEvent.STATUS_SUCCESS,
                               business=business, actor=actor, resource_type="StockTransfer",
                               resource_id=str(locked.pk), details={"reason": (reason or "").strip()},
                               ip_address=ip_address)
    except ValidationError as exc:
        record_audit_event(event_type="stock_transfer_reverse_rejected", status=AuditEvent.STATUS_REJECTED,
                           business=business, actor=actor, resource_type="StockTransfer",
                           resource_id=str(transfer.pk), details={"error": str(exc)}, ip_address=ip_address)
        raise
    transfer.refresh_from_db()
    return transfer


def stock_by_warehouse(business: Business, item: Item) -> list[tuple[Warehouse, int]]:
    rows = (StockBalance.objects.filter(business=business, item=item).exclude(qty_milli=0)
            .select_related("warehouse").order_by("-warehouse__is_default", "warehouse__name"))
    return [(b.warehouse, b.qty_milli) for b in rows]


__all__ = [
    "SOURCE_IN", "SOURCE_OUT", "StockMovement", "TransferLineInput", "active_warehouses", "pick_warehouse",
    "post_stock_transfer", "reverse_stock_transfer", "save_warehouse", "stock_by_warehouse", "warehouse_values",
]

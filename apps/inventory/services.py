"""Inventory domain services: Warehouse, Item, Costing Engine, D-08 floor, StockCount, Rebuild."""

from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Iterable

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.idempotency import acquire_idempotency_slot, complete_idempotency_slot
from apps.core.locking import acquire_posting_locks
from apps.core.models import AuditEvent, Business, DocumentCounter, SettingChange, User
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_CHANGE_NEGATIVE_POLICY,
    PERM_POST_DOCUMENT,
    PERM_POST_STOCK_COUNT,
    PERM_REVERSE_DOCUMENT,
)
from apps.core.services import record_audit_event, require_business_permission
from apps.core.types import format_qty_milli, normalize_digits, round_half_up_abs, to_persian_digits
from apps.inventory.models import (
    Item,
    StockBalance,
    StockCount,
    StockCountLine,
    StockMovement,
    UnitConversion,
    Warehouse,
)
from apps.inventory.source_types import NORMAL_OUTBOUND_SOURCE_TYPES, SRC_STOCK_COUNT
from apps.ledger.models import Account, FiscalYear, JournalEntry
from apps.ledger.services import (
    JournalLineInput,
    post_journal_entry,
    reverse_journal_entry,
    verify_source_parity,
)


@dataclass(frozen=True)
class OutboundStockResult:
    movement: StockMovement
    cost_rial: int
    is_provisional: bool
    primary_journal_lines: list[JournalLineInput] = field(default_factory=list)
    extra_movements: list[StockMovement] = field(default_factory=list)
    extra_journal_lines: list[JournalLineInput] = field(default_factory=list)

    def journal_lines(self) -> list[JournalLineInput]:
        """Return all primary and adjustment journal lines so callers never drop extras."""
        return [*self.primary_journal_lines, *self.extra_journal_lines]


@dataclass(frozen=True)
class InboundStockResult:
    movement: StockMovement
    reval_movement: StockMovement | None
    covered_qty_milli: int
    consumed_provisional_value: int
    inbound_covered_value: int
    p17_diff: int
    p17_journal_lines: list[JournalLineInput] = field(default_factory=list)
    effective_value_rial: int = 0


@dataclass(frozen=True)
class StockCountLineInput:
    item: Item | int | str
    counted_qty_milli: int
    unit_valuation_rial: int | None = None


def ensure_default_warehouse(business: Business) -> Warehouse:
    """Idempotently ensure one active default warehouse exists for the business."""
    wh = Warehouse.objects.filter(business=business, is_default=True).first()
    if wh is not None:
        return wh
    return Warehouse.objects.create(
        business=business,
        name="انبار اصلی",
        is_active=True,
        is_default=True,
    )


def ensure_stock_balance_row(
    *, business: Business, item: Item, warehouse: Warehouse
) -> StockBalance:
    """Ensure a StockBalance row exists via INSERT ... ON CONFLICT DO NOTHING."""
    table = StockBalance._meta.db_table
    sql = f"""
        INSERT INTO {table} (
            business_id, item_id, warehouse_id,
            qty_milli, value_rial, last_purchase_unit_cost,
            uncovered_negative_qty_milli, uncovered_negative_value_rial
        )
        VALUES (%s, %s, %s, 0, 0, 0, 0, 0)
        ON CONFLICT (business_id, item_id, warehouse_id) DO NOTHING
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, [business.id, item.id, warehouse.id])
    return StockBalance.objects.get(business=business, item=item, warehouse=warehouse)


def lock_stock_balances_for_items(
    *, business: Business, warehouse: Warehouse, items: Iterable[Item]
) -> dict[int, StockBalance]:
    """Ensure and lock StockBalance rows in ascending item_id order (Section 5.2)."""
    unique_items = sorted({it.id: it for it in items}.values(), key=lambda x: x.id)
    if not unique_items:
        return {}
    for it in unique_items:
        ensure_stock_balance_row(business=business, item=it, warehouse=warehouse)
    locked = (
        StockBalance.objects.select_for_update()
        .filter(
            business=business,
            warehouse=warehouse,
            item_id__in=[it.id for it in unique_items],
        )
        .order_by("item_id")
    )
    return {bal.item_id: bal for bal in locked}


def create_item(
    *,
    business: Business,
    item_type: str,
    code: str,
    name: str,
    actor: User,
    base_unit: str = "عدد",
    is_integer_only: bool = True,
    default_sale_price: int = 0,
    default_purchase_price: int = 0,
    revenue_account: Account | str | int | None = None,
    negative_stock_policy: str = Item.NEG_INHERIT,
    tax_label: str = Item.TAX_UNKNOWN,
    barcode: str = "",
    unit_conversions: list[tuple[str, int]] | None = None,
    ip_address: str | None = None,
) -> Item:
    """Create a goods or service item; auto-creates zero StockBalance for goods."""
    require_business_permission(
        actor,
        business,
        PERM_ADD_ACCOUNT,
        resource_type="Item",
        ip_address=ip_address,
        action_label="create_item",
    )

    if isinstance(default_sale_price, (float, bool)) or not isinstance(default_sale_price, int):
        raise TypeError("default_sale_price must be integer Rials")
    if isinstance(default_purchase_price, (float, bool)) or not isinstance(default_purchase_price, int):
        raise TypeError("default_purchase_price must be integer Rials")

    clean_code = normalize_digits(code)
    clean_name = (name or "").strip()
    if not clean_code or not clean_name:
        raise ValidationError("کد و نام کالا/خدمت الزامی است.")

    if item_type not in (Item.TYPE_GOODS, Item.TYPE_SERVICE):
        raise ValidationError("نوع کالا/خدمت نامعتبر است.")
    if tax_label not in (Item.TAX_UNKNOWN, Item.TAX_EXEMPT, Item.TAX_TAXABLE):
        raise ValidationError("برچسب مالیاتی نامعتبر است.")

    if revenue_account is None:
        default_code = "4101" if item_type == Item.TYPE_GOODS else "4102"
        rev_acc = Account.objects.filter(business=business, code=default_code).first()
    elif isinstance(revenue_account, Account):
        rev_acc = revenue_account if revenue_account.business_id == business.id else None
    elif isinstance(revenue_account, int) and not isinstance(revenue_account, bool):
        rev_acc = Account.objects.filter(business=business, pk=revenue_account).first()
    elif isinstance(revenue_account, str):
        rev_acc = Account.objects.filter(
            business=business, code=normalize_digits(revenue_account)
        ).first()
    else:
        rev_acc = None

    if rev_acc is None:
        raise ValidationError("حساب درآمد یافت نشد.")

    if Item.objects.filter(business=business, code=clean_code).exists():
        raise ValidationError("کد کالا/خدمت تکراری است.")

    with transaction.atomic():
        item = Item.objects.create(
            business=business,
            item_type=item_type,
            code=clean_code,
            barcode=(barcode or "").strip(),
            name=clean_name,
            base_unit=(base_unit or "عدد").strip() or "عدد",
            is_integer_only=is_integer_only,
            default_sale_price=default_sale_price,
            default_purchase_price=default_purchase_price,
            revenue_account=rev_acc,
            negative_stock_policy=negative_stock_policy,
            tax_label=tax_label,
            is_active=True,
        )

        for unit_name, factor_milli in unit_conversions or []:
            if isinstance(factor_milli, (float, bool)) or not isinstance(factor_milli, int):
                raise TypeError("factor_milli must be integer")
            UnitConversion.objects.create(
                item=item,
                unit_name=unit_name.strip(),
                factor_milli=factor_milli,
            )

        if item.item_type == Item.TYPE_GOODS:
            default_wh = ensure_default_warehouse(business)
            ensure_stock_balance_row(business=business, item=item, warehouse=default_wh)

        record_audit_event(
            event_type="item_created",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="Item",
            resource_id=str(item.pk),
            details={"code": item.code, "item_type": item.item_type},
            ip_address=ip_address,
        )

    return item


def update_item_negative_policy(
    *,
    item: Item,
    negative_stock_policy: str,
    reason: str,
    actor: User,
    ip_address: str | None = None,
) -> SettingChange | None:
    """Update Item.negative_stock_policy (manager only, mandatory reason, logs SettingChange + AuditEvent)."""
    require_business_permission(
        actor,
        item.business,
        PERM_CHANGE_NEGATIVE_POLICY,
        resource_type="Item",
        resource_id=str(item.pk),
        ip_address=ip_address,
        action_label="update_item_negative_policy",
    )

    clean_reason = (reason or "").strip()
    if not clean_reason:
        record_audit_event(
            event_type="item_policy_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=item.business,
            actor=actor,
            resource_type="Item",
            resource_id=str(item.pk),
            details={"error": "دلیل تغییر سیاست الزامی است."},
            ip_address=ip_address,
        )
        raise ValidationError({"reason": "ذکر دلیل تغییر سیاست الزامی است."})

    valid = {Item.NEG_INHERIT, Item.NEG_ALLOW, Item.NEG_BLOCK}
    if negative_stock_policy not in valid:
        raise ValidationError("سیاست موجودی منفی نامعتبر است.")

    if item.negative_stock_policy == negative_stock_policy:
        return None

    with transaction.atomic():
        locked = Item.objects.select_for_update().get(pk=item.pk)
        old_val = locked.negative_stock_policy
        locked.negative_stock_policy = negative_stock_policy
        locked.save(update_fields=["negative_stock_policy", "updated_at"])

        change = SettingChange.objects.create(
            business=locked.business,
            actor=actor,
            setting_key=f"item:{locked.code}:negative_stock_policy",
            old_value=old_val,
            new_value=negative_stock_policy,
            reason=clean_reason,
        )
        record_audit_event(
            event_type="item_policy_changed",
            status=AuditEvent.STATUS_SUCCESS,
            business=locked.business,
            actor=actor,
            resource_type="Item",
            resource_id=str(locked.pk),
            details={"code": locked.code, "old": old_val, "new": negative_stock_policy, "reason": clean_reason},
            ip_address=ip_address,
        )

    item.refresh_from_db()
    return change


def check_backdated_stock_floor(
    *,
    business: Business,
    item: Item,
    effective_date: datetime.date,
    warehouse_id: int | None = None,
) -> None:
    """Enforce D-08: reject any stock movement dated strictly before an existing movement for the same item.

    Review 2026-12-14 (M-H24): the moving average is kept per warehouse, so
    with a warehouse given only that warehouse's movements count."""
    newer = StockMovement.objects.filter(
        business=business,
        item=item,
        effective_date__gt=effective_date,
    )
    if warehouse_id is not None:
        newer = newer.filter(warehouse_id=warehouse_id)
    newer_exists = newer.exists()
    if newer_exists:
        raise ValidationError(
            f"تاریخ مؤثر ({effective_date}) نمی‌تواند پیش از آخرین حرکت قطعی ثبت‌شده برای کالای «{item.name}» باشد."
        )


def compute_current_moving_avg_per_milli(bal: StockBalance) -> Fraction:
    """Fix-03: Exact Fraction(post_value, post_qty) of latest non-normal-outbound movement."""
    if bal.qty_milli <= 0 or bal.value_rial <= 0:
        return Fraction(0)

    last_non_normal = (
        StockMovement.objects.filter(
            business_id=bal.business_id,
            item_id=bal.item_id,
            warehouse_id=bal.warehouse_id,
        )
        .exclude(
            direction=StockMovement.DIR_OUT,
            movement_type=StockMovement.TYPE_PRIMARY,
            source_type__in=NORMAL_OUTBOUND_SOURCE_TYPES,
        )
        .order_by("-effective_date", "-id")
        .first()
    )
    if (
        last_non_normal is None
        or last_non_normal.post_qty_milli <= 0
        or last_non_normal.post_value_rial <= 0
    ):
        return Fraction(0)

    return Fraction(last_non_normal.post_value_rial, last_non_normal.post_qty_milli)


def preview_outbound_cost(
    *,
    bal: StockBalance,
    item: Item,
    qty_milli: int,
) -> tuple[int, bool, str | None]:
    """Read-only estimate of outbound cost and warning/blocking status for preflight."""
    if bal.qty_milli >= qty_milli:
        avg = compute_current_moving_avg_per_milli(bal)
        if qty_milli == bal.qty_milli:
            cost = bal.value_rial
        else:
            cost = min(round_half_up_abs(qty_milli * avg), bal.value_rial)
        return cost, False, None

    policy = item.effective_negative_policy()
    pos_qty = max(0, bal.qty_milli)
    pos_cost = bal.value_rial if pos_qty > 0 else 0
    neg_qty = qty_milli - pos_qty
    avg = compute_current_moving_avg_per_milli(bal)
    if avg > 0:
        prov_unit = avg
    elif bal.last_purchase_unit_cost > 0:
        prov_unit = Fraction(bal.last_purchase_unit_cost, 1000)
    else:
        prov_unit = Fraction(0)
    neg_cost = round_half_up_abs(neg_qty * prov_unit)
    total_cost = pos_cost + neg_cost

    if policy == Item.NEG_BLOCK:
        return total_cost, True, f"موجودی کالای «{item.name}» کافی نیست."
    return total_cost, True, f"موجودی کالای «{item.name}» منفی می‌شود (ثبت با بهای موقت)."


def record_outbound_stock(
    *,
    bal: StockBalance,
    item: Item,
    warehouse: Warehouse,
    effective_date: datetime.date,
    qty_milli: int,
    source_type: str,
    source_id: int,
    source_line_id: int,
    movement_type: str = StockMovement.TYPE_PRIMARY,
    override_cost_rial: int | None = None,
    force_block: bool = False,
    primary_debit_account: str = "",
    primary_rule_code: str = "",
    primary_description: str = "",
) -> OutboundStockResult:
    """Mutate locked StockBalance and append immutable outbound StockMovement."""
    if item.item_type != Item.TYPE_GOODS:
        raise ValidationError("حرکت انبار فقط برای اقلام کالایی مجاز است.")
    if isinstance(qty_milli, (float, bool)) or not isinstance(qty_milli, int):
        raise TypeError("qty_milli must be integer")
    if qty_milli <= 0:
        raise ValidationError("تعداد خروج باید مثبت باشد.")
    if item.is_integer_only and qty_milli % 1000 != 0:
        raise ValidationError(f"کالای «{item.name}» فقط تعداد صحیح می‌پذیرد.")

    check_backdated_stock_floor(
        business=bal.business, item=item, effective_date=effective_date,
        warehouse_id=bal.warehouse_id,
    )

    extra_movements: list[StockMovement] = []
    extra_journal_lines: list[JournalLineInput] = []

    if override_cost_rial is not None:
        if isinstance(override_cost_rial, (float, bool)) or not isinstance(
            override_cost_rial, int
        ):
            raise TypeError("override_cost_rial must be integer Rials")
        if bal.qty_milli < qty_milli:
            raise ValidationError(
                f"موجودی فعلی کالای «{item.name}» برای خروج ({qty_milli}) کافی نیست."
            )
        prev_avg = compute_current_moving_avg_per_milli(bal)
        cost_rial = override_cost_rial
        is_provisional = False

        bal.qty_milli -= qty_milli
        bal.value_rial -= cost_rial
        bal.uncovered_negative_qty_milli = max(0, -bal.qty_milli)
        bal.save(
            update_fields=["qty_milli", "value_rial", "uncovered_negative_qty_milli"]
        )
        mv = StockMovement.objects.create(
            business=bal.business,
            item=item,
            warehouse=warehouse,
            effective_date=effective_date,
            movement_type=movement_type,
            direction=StockMovement.DIR_OUT,
            qty_milli=qty_milli,
            value_rial=cost_rial,
            post_qty_milli=bal.qty_milli,
            post_value_rial=bal.value_rial,
            post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
            post_uncovered_value_rial=bal.uncovered_negative_value_rial,
            is_provisional=False,
            source_type=source_type,
            source_id=source_id,
            source_line_id=source_line_id,
        )

        # P-07 post-return invariants
        if bal.qty_milli == 0 and bal.value_rial != 0:
            rem_val = bal.value_rial
            if rem_val > 0:
                bal.value_rial = 0
                bal.save(update_fields=["value_rial"])
                extra_movements.append(
                    StockMovement.objects.create(
                        business=bal.business,
                        item=item,
                        warehouse=warehouse,
                        effective_date=effective_date,
                        movement_type=StockMovement.TYPE_RETURN_DIFF,
                        direction=StockMovement.DIR_OUT,
                        qty_milli=0,
                        value_rial=rem_val,
                        post_qty_milli=0,
                        post_value_rial=0,
                        post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
                        post_uncovered_value_rial=bal.uncovered_negative_value_rial,
                        is_provisional=False,
                        source_type=source_type,
                        source_id=source_id,
                        source_line_id=source_line_id,
                    )
                )
                extra_journal_lines.extend(
                    [
                        JournalLineInput(account="5101", debit=rem_val, rule_code="P-07"),
                        JournalLineInput(
                            account="1106",
                            credit=rem_val,
                            dimension_type="item",
                            dimension_id=item.id,
                            rule_code="P-07",
                        ),
                    ]
                )
            else:
                abs_rem = -rem_val
                bal.value_rial = 0
                bal.save(update_fields=["value_rial"])
                extra_movements.append(
                    StockMovement.objects.create(
                        business=bal.business,
                        item=item,
                        warehouse=warehouse,
                        effective_date=effective_date,
                        movement_type=StockMovement.TYPE_RETURN_DIFF,
                        direction=StockMovement.DIR_IN,
                        qty_milli=0,
                        value_rial=abs_rem,
                        post_qty_milli=0,
                        post_value_rial=0,
                        post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
                        post_uncovered_value_rial=bal.uncovered_negative_value_rial,
                        is_provisional=False,
                        source_type=source_type,
                        source_id=source_id,
                        source_line_id=source_line_id,
                    )
                )
                extra_journal_lines.extend(
                    [
                        JournalLineInput(
                            account="1106",
                            debit=abs_rem,
                            dimension_type="item",
                            dimension_id=item.id,
                            rule_code="P-07",
                        ),
                        JournalLineInput(account="5101", credit=abs_rem, rule_code="P-07"),
                    ]
                )
        elif bal.qty_milli > 0 and bal.value_rial < 0:
            target_val = round_half_up_abs(bal.qty_milli * prev_avg)
            diff = target_val - bal.value_rial
            bal.value_rial = target_val
            bal.save(update_fields=["value_rial"])
            extra_movements.append(
                StockMovement.objects.create(
                    business=bal.business,
                    item=item,
                    warehouse=warehouse,
                    effective_date=effective_date,
                    movement_type=StockMovement.TYPE_RETURN_DIFF,
                    direction=StockMovement.DIR_IN,
                    qty_milli=0,
                    value_rial=diff,
                    post_qty_milli=bal.qty_milli,
                    post_value_rial=bal.value_rial,
                    post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
                    post_uncovered_value_rial=bal.uncovered_negative_value_rial,
                    is_provisional=False,
                    source_type=source_type,
                    source_id=source_id,
                    source_line_id=source_line_id,
                )
            )
            extra_journal_lines.extend(
                [
                    JournalLineInput(
                        account="1106",
                        debit=diff,
                        dimension_type="item",
                        dimension_id=item.id,
                        rule_code="P-07",
                    ),
                    JournalLineInput(account="5101", credit=diff, rule_code="P-07"),
                ]
            )

        return OutboundStockResult(
            movement=mv,
            cost_rial=cost_rial,
            is_provisional=False,
            extra_movements=extra_movements,
            extra_journal_lines=extra_journal_lines,
        )

    # Normal outbound (sales / stock count shortage)
    if bal.qty_milli < qty_milli:
        policy = Item.NEG_BLOCK if force_block else item.effective_negative_policy()
        if policy == Item.NEG_BLOCK:
            raise ValidationError(f"موجودی کالای «{item.name}» برای خروج کافی نیست.")

        pos_qty = max(0, bal.qty_milli)
        pos_cost = bal.value_rial if pos_qty > 0 else 0
        neg_qty = qty_milli - pos_qty
        avg = compute_current_moving_avg_per_milli(bal)
        if avg > 0:
            prov_unit = avg
        elif bal.last_purchase_unit_cost > 0:
            prov_unit = Fraction(bal.last_purchase_unit_cost, 1000)
        else:
            prov_unit = Fraction(0)
        neg_cost = round_half_up_abs(neg_qty * prov_unit)
        cost_rial = pos_cost + neg_cost
        is_provisional = True

        bal.qty_milli -= qty_milli
        bal.value_rial -= cost_rial
        bal.uncovered_negative_qty_milli = max(0, -bal.qty_milli)
        bal.uncovered_negative_value_rial += neg_cost
        bal.save(
            update_fields=[
                "qty_milli",
                "value_rial",
                "uncovered_negative_qty_milli",
                "uncovered_negative_value_rial",
            ]
        )
    else:
        avg = compute_current_moving_avg_per_milli(bal)
        if qty_milli == bal.qty_milli:
            cost_rial = bal.value_rial
        else:
            cost_rial = min(round_half_up_abs(qty_milli * avg), bal.value_rial)
        is_provisional = False

        bal.qty_milli -= qty_milli
        bal.value_rial -= cost_rial
        if bal.qty_milli == 0:
            bal.value_rial = 0
        bal.uncovered_negative_qty_milli = 0
        bal.save(
            update_fields=["qty_milli", "value_rial", "uncovered_negative_qty_milli"]
        )

    mv = StockMovement.objects.create(
        business=bal.business,
        item=item,
        warehouse=warehouse,
        effective_date=effective_date,
        movement_type=movement_type,
        direction=StockMovement.DIR_OUT,
        qty_milli=qty_milli,
        value_rial=cost_rial,
        post_qty_milli=bal.qty_milli,
        post_value_rial=bal.value_rial,
        post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
        post_uncovered_value_rial=bal.uncovered_negative_value_rial,
        is_provisional=is_provisional,
        source_type=source_type,
        source_id=source_id,
        source_line_id=source_line_id,
    )
    primary_lines: list[JournalLineInput] = []
    if cost_rial > 0 and primary_debit_account:
        primary_lines = [
            JournalLineInput(
                account=primary_debit_account,
                debit=cost_rial,
                description=primary_description or item.name,
                rule_code=primary_rule_code,
            ),
            JournalLineInput(
                account="1106",
                credit=cost_rial,
                description=primary_description or item.name,
                dimension_type="item",
                dimension_id=item.id,
                rule_code=primary_rule_code,
            ),
        ]
    return OutboundStockResult(
        movement=mv,
        cost_rial=cost_rial,
        is_provisional=is_provisional,
        primary_journal_lines=primary_lines,
    )


def record_inbound_stock(
    *,
    bal: StockBalance,
    item: Item,
    warehouse: Warehouse,
    effective_date: datetime.date,
    qty_milli: int,
    value_rial: int,
    source_type: str,
    source_id: int,
    source_line_id: int,
    movement_type: str = StockMovement.TYPE_PRIMARY,
    is_sales_return: bool = False,
    update_last_purchase_cost: bool = False,
) -> InboundStockResult:
    """Mutate locked StockBalance for inbound (purchase, sales return, surplus) and emit P-17 if needed."""
    if item.item_type != Item.TYPE_GOODS:
        raise ValidationError("حرکت انبار فقط برای اقلام کالایی مجاز است.")
    if isinstance(qty_milli, (float, bool)) or isinstance(value_rial, (float, bool)):
        raise TypeError("float/bool is forbidden for inventory quantities and values")
    if qty_milli <= 0 or value_rial < 0:
        raise ValidationError("تعداد ورود باید مثبت و ارزش غیرمنفی باشد.")
    if item.is_integer_only and qty_milli % 1000 != 0:
        raise ValidationError(f"کالای «{item.name}» فقط تعداد صحیح می‌پذیرد.")

    check_backdated_stock_floor(
        business=bal.business, item=item, effective_date=effective_date,
        warehouse_id=bal.warehouse_id,
    )

    if update_last_purchase_cost and value_rial > 0:
        bal.last_purchase_unit_cost = round_half_up_abs(
            Fraction(value_rial * 1000, qty_milli)
        )

    covered_qty = 0
    consumed_provisional = 0
    inbound_covered_value = 0
    p17_diff = 0
    p17_journal_lines: list[JournalLineInput] = []
    reval_mv: StockMovement | None = None
    effective_value = value_rial

    if bal.qty_milli < 0 and bal.uncovered_negative_qty_milli > 0:
        covered_qty = min(qty_milli, bal.uncovered_negative_qty_milli)
        if covered_qty == bal.uncovered_negative_qty_milli:
            consumed_provisional = bal.uncovered_negative_value_rial
        else:
            consumed_provisional = (
                bal.uncovered_negative_value_rial * covered_qty
            ) // bal.uncovered_negative_qty_milli

        if is_sales_return:
            # Section 9.2 item 3: Sales return covering negative stock returns at consumed_provisional, no P-17.
            if covered_qty == qty_milli:
                effective_value = consumed_provisional
            else:
                rem_qty = qty_milli - covered_qty
                rem_value = round_half_up_abs(Fraction(value_rial * rem_qty, qty_milli))
                effective_value = consumed_provisional + rem_value

            bal.qty_milli += qty_milli
            bal.value_rial += effective_value
            bal.uncovered_negative_qty_milli = max(0, -bal.qty_milli)
            bal.uncovered_negative_value_rial -= consumed_provisional
            if bal.qty_milli == 0:
                bal.value_rial = 0
                bal.uncovered_negative_value_rial = 0
            bal.save(
                update_fields=[
                    "qty_milli",
                    "value_rial",
                    "last_purchase_unit_cost",
                    "uncovered_negative_qty_milli",
                    "uncovered_negative_value_rial",
                ]
            )
            mv = StockMovement.objects.create(
                business=bal.business,
                item=item,
                warehouse=warehouse,
                effective_date=effective_date,
                movement_type=movement_type,
                direction=StockMovement.DIR_IN,
                qty_milli=qty_milli,
                value_rial=effective_value,
                post_qty_milli=bal.qty_milli,
                post_value_rial=bal.value_rial,
                post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
                post_uncovered_value_rial=bal.uncovered_negative_value_rial,
                is_provisional=False,
                source_type=source_type,
                source_id=source_id,
                source_line_id=source_line_id,
            )
            return InboundStockResult(
                movement=mv,
                reval_movement=None,
                covered_qty_milli=covered_qty,
                consumed_provisional_value=consumed_provisional,
                inbound_covered_value=consumed_provisional,
                p17_diff=0,
                p17_journal_lines=[],
                effective_value_rial=effective_value,
            )

        # Purchase or positive stock count covering negative stock -> P-17 adjustment
        if covered_qty == qty_milli:
            inbound_covered_value = value_rial
        else:
            inbound_covered_value = round_half_up_abs(
                Fraction(value_rial * covered_qty, qty_milli)
            )
        p17_diff = inbound_covered_value - consumed_provisional

        bal.qty_milli += qty_milli
        bal.value_rial += value_rial
        bal.uncovered_negative_qty_milli = max(0, -bal.qty_milli)
        bal.uncovered_negative_value_rial -= consumed_provisional
        if bal.qty_milli >= 0:
            bal.uncovered_negative_value_rial = 0

        bal.save(
            update_fields=[
                "qty_milli",
                "value_rial",
                "last_purchase_unit_cost",
                "uncovered_negative_qty_milli",
                "uncovered_negative_value_rial",
            ]
        )

        mv = StockMovement.objects.create(
            business=bal.business,
            item=item,
            warehouse=warehouse,
            effective_date=effective_date,
            movement_type=movement_type,
            direction=StockMovement.DIR_IN,
            qty_milli=qty_milli,
            value_rial=value_rial,
            post_qty_milli=bal.qty_milli,
            post_value_rial=bal.value_rial,
            post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
            post_uncovered_value_rial=bal.uncovered_negative_value_rial,
            is_provisional=False,
            source_type=source_type,
            source_id=source_id,
            source_line_id=source_line_id,
        )

        if p17_diff != 0:
            bal.value_rial -= p17_diff
            if bal.qty_milli == 0:
                bal.value_rial = 0
            bal.save(update_fields=["value_rial"])

            reval_dir = StockMovement.DIR_OUT if p17_diff > 0 else StockMovement.DIR_IN
            reval_abs = abs(p17_diff)
            reval_mv = StockMovement.objects.create(
                business=bal.business,
                item=item,
                warehouse=warehouse,
                effective_date=effective_date,
                movement_type=StockMovement.TYPE_NEGATIVE_REVAL,
                direction=reval_dir,
                qty_milli=0,
                value_rial=reval_abs,
                post_qty_milli=bal.qty_milli,
                post_value_rial=bal.value_rial,
                post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
                post_uncovered_value_rial=bal.uncovered_negative_value_rial,
                is_provisional=False,
                source_type=source_type,
                source_id=source_id,
                source_line_id=source_line_id,
            )
            if p17_diff > 0:
                p17_journal_lines = [
                    JournalLineInput(account="5101", debit=reval_abs, description="تعدیل بهای موجودی منفی", rule_code="P-17"),
                    JournalLineInput(
                        account="1106",
                        credit=reval_abs,
                        description="تعدیل بهای موجودی منفی",
                        dimension_type="item",
                        dimension_id=item.id,
                        rule_code="P-17",
                    ),
                ]
            else:
                p17_journal_lines = [
                    JournalLineInput(
                        account="1106",
                        debit=reval_abs,
                        description="تعدیل بهای موجودی منفی",
                        dimension_type="item",
                        dimension_id=item.id,
                        rule_code="P-17",
                    ),
                    JournalLineInput(account="5101", credit=reval_abs, description="تعدیل بهای موجودی منفی", rule_code="P-17"),
                ]

        return InboundStockResult(
            movement=mv,
            reval_movement=reval_mv,
            covered_qty_milli=covered_qty,
            consumed_provisional_value=consumed_provisional,
            inbound_covered_value=inbound_covered_value,
            p17_diff=p17_diff,
            p17_journal_lines=p17_journal_lines,
            effective_value_rial=value_rial,
        )

    # Normal positive-stock inbound
    bal.qty_milli += qty_milli
    bal.value_rial += value_rial
    bal.save(
        update_fields=["qty_milli", "value_rial", "last_purchase_unit_cost"]
    )
    mv = StockMovement.objects.create(
        business=bal.business,
        item=item,
        warehouse=warehouse,
        effective_date=effective_date,
        movement_type=movement_type,
        direction=StockMovement.DIR_IN,
        qty_milli=qty_milli,
        value_rial=value_rial,
        post_qty_milli=bal.qty_milli,
        post_value_rial=bal.value_rial,
        post_uncovered_qty_milli=bal.uncovered_negative_qty_milli,
        post_uncovered_value_rial=bal.uncovered_negative_value_rial,
        is_provisional=False,
        source_type=source_type,
        source_id=source_id,
        source_line_id=source_line_id,
    )
    return InboundStockResult(
        movement=mv,
        reval_movement=None,
        covered_qty_milli=0,
        consumed_provisional_value=0,
        inbound_covered_value=0,
        p17_diff=0,
        p17_journal_lines=[],
        effective_value_rial=value_rial,
    )


def record_opening_stock_movement(
    *,
    business: Business,
    item: Item,
    warehouse: Warehouse,
    effective_date: datetime.date,
    qty_milli: int,
    value_rial: int,
    source_type: str,
    source_id: int,
    source_line_id: int,
    movement_type: str = StockMovement.TYPE_OPENING,
    direction: str = StockMovement.DIR_IN,
) -> StockMovement:
    """Opening-balance stock movement wrapper (used by Stage 3 P-18 and its reversal)."""
    with transaction.atomic():
        bal = lock_stock_balances_for_items(
            business=business, warehouse=warehouse, items=[item]
        )[item.id]
        if direction == StockMovement.DIR_IN:
            res = record_inbound_stock(
                bal=bal,
                item=item,
                warehouse=warehouse,
                effective_date=effective_date,
                qty_milli=qty_milli,
                value_rial=value_rial,
                source_type=source_type,
                source_id=source_id,
                source_line_id=source_line_id,
                movement_type=movement_type,
                update_last_purchase_cost=True,
            )
            return res.movement
        res_out = record_outbound_stock(
            bal=bal,
            item=item,
            warehouse=warehouse,
            effective_date=effective_date,
            qty_milli=qty_milli,
            source_type=source_type,
            source_id=source_id,
            source_line_id=source_line_id,
            movement_type=movement_type,
            override_cost_rial=value_rial,
            force_block=True,
        )
        return res_out.movement


def _resolve_item(business: Business, ref: Item | int | str) -> Item | None:
    if isinstance(ref, Item):
        return ref if ref.business_id == business.id else None
    if isinstance(ref, int) and not isinstance(ref, bool):
        return Item.objects.filter(business=business, pk=ref).first()
    if isinstance(ref, str):
        return Item.objects.filter(business=business, code=normalize_digits(ref)).first()
    return None


def post_stock_count(
    *,
    business: Business,
    effective_date: datetime.date,
    lines: Iterable[StockCountLineInput | dict],
    actor: User,
    warehouse: Warehouse | None = None,
    description: str = "سند شمارش و تعدیل انبار",
    idempotency_key: str | None = None,
    ip_address: str | None = None,
) -> StockCount:
    """Post a physical StockCount adjusting shortages (P-15) and surpluses (P-16)."""
    require_business_permission(
        actor,
        business,
        PERM_POST_STOCK_COUNT,
        resource_type="StockCount",
        ip_address=ip_address,
        action_label="post_stock_count",
    )

    wh = warehouse or ensure_default_warehouse(business)
    if wh.business_id != business.id or not wh.is_active:
        raise ValidationError("انبار معتبر نیست.")

    if business.lock_date is not None and effective_date <= business.lock_date:
        raise ValidationError("تاریخ شمارش در بازه قفل‌شده قرار دارد.")

    fy = FiscalYear.objects.filter(
        business=business, start_date__lte=effective_date, end_date__gte=effective_date
    ).first()
    if fy is None or fy.status != FiscalYear.STATUS_OPEN:
        raise ValidationError("سال مالی باز متناظر با تاریخ شمارش یافت نشد.")

    coerced: list[StockCountLineInput] = []
    for raw in lines:
        if isinstance(raw, StockCountLineInput):
            coerced.append(raw)
        elif isinstance(raw, dict):
            coerced.append(StockCountLineInput(**raw))
        else:
            raise TypeError("Unsupported StockCount line input")

    if not coerced:
        raise ValidationError("سند شمارش باید دست‌کم یک ردیف کالا داشته باشد.")

    resolved_items: list[tuple[Item, int, int | None]] = []
    seen_item_ids: set[int] = set()
    for idx, line in enumerate(coerced, start=1):
        item_obj = _resolve_item(business, line.item)
        if item_obj is None or item_obj.item_type != Item.TYPE_GOODS or not item_obj.is_active:
            raise ValidationError(f"ردیف {idx}: کالای فعال یافت نشد.")
        if item_obj.id in seen_item_ids:
            raise ValidationError(f"کالای «{item_obj.name}» تکراری است.")
        seen_item_ids.add(item_obj.id)

        if isinstance(line.counted_qty_milli, (float, bool)) or not isinstance(
            line.counted_qty_milli, int
        ):
            raise TypeError("counted_qty_milli must be integer")
        if line.counted_qty_milli < 0:
            raise ValidationError(f"ردیف {to_persian_digits(idx)}: موجودی شمارش‌شده نمی‌تواند منفی باشد.")
        if item_obj.is_integer_only and line.counted_qty_milli % 1000 != 0:
            raise ValidationError(f"ردیف {idx}: کالای «{item_obj.name}» فقط تعداد صحیح می‌پذیرد.")
        if line.unit_valuation_rial is not None:
            if isinstance(line.unit_valuation_rial, (float, bool)) or not isinstance(
                line.unit_valuation_rial, int
            ):
                raise TypeError("unit_valuation_rial must be integer Rials")
            if line.unit_valuation_rial <= 0:
                raise ValidationError(f"ردیف {idx}: ارزش واحد کاربر باید مثبت باشد.")
        resolved_items.append((item_obj, line.counted_qty_milli, line.unit_valuation_rial))

    clean_idem = (idempotency_key or "").strip() or None
    payload_hash = hashlib.sha256(
        json.dumps(
            {
                "business_id": business.id,
                "warehouse_id": wh.id,
                "effective_date": effective_date.isoformat(),
                "lines": [(it.id, c_qty, u_val) for it, c_qty, u_val in resolved_items],
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    if clean_idem is not None:
        existing = StockCount.objects.filter(
            business=business, idempotency_key=clean_idem
        ).first()
        if existing is not None:
            if existing.payload_hash == payload_hash:
                return existing
            raise ValidationError("کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.")

    try:
        with transaction.atomic():
            slot, is_dup = acquire_idempotency_slot(business, clean_idem, payload_hash)
            if is_dup and slot is not None and slot.result_id is not None:
                return StockCount.objects.get(business=business, pk=slot.result_id)

            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=fy.id,
                stock_items=[(it.id, wh.id) for it, _, _ in resolved_items],
            )
            locked_biz = Business.objects.get(pk=business.id)
            if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
                raise ValidationError("تاریخ شمارش در بازه قفل‌شده قرار دارد.")
            locked_fy = FiscalYear.objects.get(pk=fy.id)
            if locked_fy.status != FiscalYear.STATUS_OPEN:
                raise ValidationError("سال مالی باز متناظر با تاریخ شمارش یافت نشد.")

            bal_map = lock_stock_balances_for_items(
                business=business,
                warehouse=wh,
                items=[it for it, _, _ in resolved_items],
            )

            sc = StockCount.objects.create(
                business=business,
                warehouse=wh,
                fiscal_year=fy,
                number=None,
                effective_date=effective_date,
                description=(description or "سند شمارش و تعدیل انبار").strip(),
                status=StockCount.STATUS_DRAFT,
                idempotency_key=clean_idem,
                payload_hash=payload_hash,
                created_by=actor,
            )

            journal_lines: list[JournalLineInput] = []

            for idx, (item_obj, counted_qty, user_unit_val) in enumerate(
                resolved_items, start=1
            ):
                bal = bal_map[item_obj.id]
                sys_qty = bal.qty_milli
                if sys_qty < 0:
                    raise ValidationError(
                        f"موجودی سیستمی {item_obj.name} منفی است ({format_qty_milli(sys_qty)}). ابتدا فاکتور خرید جاافتاده را ثبت کنید، بعد شمارش."
                    )
                diff_qty = counted_qty - sys_qty
                line_obj = StockCountLine.objects.create(
                    stock_count=sc,
                    line_no=idx,
                    item=item_obj,
                    system_qty_milli=sys_qty,
                    counted_qty_milli=counted_qty,
                    diff_qty_milli=diff_qty,
                    unit_valuation_rial=user_unit_val,
                    movement_value_rial=0,
                )

                if diff_qty == 0:
                    continue

                if diff_qty < 0:
                    # P-15 Shortage (Fix-04: normal outbound rule; 0-cost produces 0 journal lines)
                    shortage_qty = -diff_qty
                    out_res = record_outbound_stock(
                        bal=bal,
                        item=item_obj,
                        warehouse=wh,
                        effective_date=effective_date,
                        qty_milli=shortage_qty,
                        source_type=SRC_STOCK_COUNT,
                        source_id=sc.id,
                        source_line_id=line_obj.id,
                        movement_type=StockMovement.TYPE_PRIMARY,
                        force_block=True,
                        primary_debit_account="5102",
                        primary_rule_code="P-15",
                        primary_description=f"کسری شمارش {item_obj.name}",
                    )
                    line_obj.movement_value_rial = out_res.cost_rial
                    line_obj.save(update_fields=["movement_value_rial"])
                    journal_lines.extend(out_res.journal_lines())
                else:
                    # P-16 Surplus (Fix-05: sys_qty >= 0, always credited to 5102)
                    surplus_qty = diff_qty
                    avg = compute_current_moving_avg_per_milli(bal)
                    if avg > 0:
                        unit_cost_per_milli = avg
                    elif bal.last_purchase_unit_cost > 0:
                        unit_cost_per_milli = Fraction(bal.last_purchase_unit_cost, 1000)
                    elif user_unit_val is not None and user_unit_val > 0:
                        unit_cost_per_milli = Fraction(user_unit_val, 1000)
                    else:
                        raise ValidationError(
                            f"برای اضافی کالای «{item_obj.name}» ورود ارزش واحد اجباری است."
                        )

                    if user_unit_val is not None and user_unit_val > 0 and avg <= 0:
                        unit_cost_per_milli = Fraction(user_unit_val, 1000)

                    surplus_value = round_half_up_abs(surplus_qty * unit_cost_per_milli)
                    record_inbound_stock(
                        bal=bal,
                        item=item_obj,
                        warehouse=wh,
                        effective_date=effective_date,
                        qty_milli=surplus_qty,
                        value_rial=surplus_value,
                        source_type=SRC_STOCK_COUNT,
                        source_id=sc.id,
                        source_line_id=line_obj.id,
                        movement_type=StockMovement.TYPE_PRIMARY,
                        is_sales_return=False,
                    )
                    line_obj.movement_value_rial = surplus_value
                    line_obj.save(update_fields=["movement_value_rial"])

                    if surplus_value > 0:
                        journal_lines.extend(
                            [
                                JournalLineInput(
                                    account="1106",
                                    debit=surplus_value,
                                    description=f"اضافی شمارش {item_obj.name}",
                                    dimension_type="item",
                                    dimension_id=item_obj.id,
                                    rule_code="P-16",
                                ),
                                JournalLineInput(
                                    account="5102",
                                    credit=surplus_value,
                                    description=f"اضافی شمارش {item_obj.name}",
                                    rule_code="P-16",
                                ),
                            ]
                        )

            je = None
            if journal_lines:
                je = post_journal_entry(
                    business=business,
                    effective_date=effective_date,
                    description=sc.description,
                    lines=journal_lines,
                    actor=actor,
                    fiscal_year=fy,
                    source_type="stock_count",
                    source_id=sc.id,
                    entry_role=JournalEntry.ROLE_PRIMARY,
                    rule_code="P-15",
                    is_manual=False,
                    ip_address=ip_address,
                )

            sc.number = DocumentCounter.next_number(business.id, "stock_count", fy.id)
            sc.journal_entry = je
            sc.status = StockCount.STATUS_POSTED
            sc.posted_by = actor
            sc.posted_at = timezone.now()
            sc.save(update_fields=["number", "journal_entry", "status", "posted_by", "posted_at"])
            verify_source_parity(business, "stock_count", sc.id)
            complete_idempotency_slot(slot, "stock_count", sc.id)

            record_audit_event(
                event_type="stock_count_posted",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="StockCount",
                resource_id=str(sc.pk),
                details={"number": sc.number},
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="stock_count_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="StockCount",
            details={"error": str(exc)},
            ip_address=ip_address,
        )
        raise

    return sc


def rebuild_stock_balance(
    *, business: Business, item: Item, warehouse: Warehouse
) -> dict[str, int]:
    """Read-only verification rebuilding StockBalance from immutable StockMovement history."""
    movements = StockMovement.objects.filter(
        business=business, item=item, warehouse=warehouse
    ).order_by("effective_date", "id")

    rebuilt_qty = 0
    rebuilt_value = 0
    for mv in movements:
        if mv.direction == StockMovement.DIR_IN:
            rebuilt_qty += mv.qty_milli
            rebuilt_value += mv.value_rial
        else:
            rebuilt_qty -= mv.qty_milli
            rebuilt_value -= mv.value_rial

    bal = StockBalance.objects.filter(
        business=business, item=item, warehouse=warehouse
    ).first()
    stored_qty = bal.qty_milli if bal else 0
    stored_value = bal.value_rial if bal else 0

    return {
        "stored_qty_milli": stored_qty,
        "stored_value_rial": stored_value,
        "rebuilt_qty_milli": rebuilt_qty,
        "rebuilt_value_rial": rebuilt_value,
        "qty_diff": stored_qty - rebuilt_qty,
        "value_diff": stored_value - rebuilt_value,
    }


def ensure_source_is_latest_stock_movement(
    *,
    business: Business,
    source_type: str,
    source_id: int,
    items: Iterable[Item],
) -> None:
    """Fix-02: Block reversal if any involved item has a later StockMovement from another source."""
    for item in items:
        if item.item_type != Item.TYPE_GOODS:
            continue
        has_src = StockMovement.objects.filter(
            business=business,
            item=item,
            source_type=source_type,
            source_id=source_id,
        ).exists()
        if not has_src:
            continue
        # Review 2026-12-14 (M-H24): only the warehouses this source moved.
        src_warehouses = set(
            StockMovement.objects.filter(
                business=business, item=item, source_type=source_type, source_id=source_id
            ).values_list("warehouse_id", flat=True)
        )
        item_mvs = list(
            StockMovement.objects.filter(business=business, item=item, warehouse_id__in=src_warehouses)
            .order_by("-effective_date", "-id")
            .values("source_type", "source_id")
        )
        reversed_pairs: set[tuple[str, int]] = set()
        for row in item_mvs:
            st = row["source_type"]
            sid = row["source_id"]
            if st.endswith("_reversal"):
                reversed_pairs.add((st[: -len("_reversal")], sid))
                reversed_pairs.add((st, sid))

        last_active = next(
            (
                row
                for row in item_mvs
                if (row["source_type"], row["source_id"]) not in reversed_pairs
            ),
            None,
        )
        if (
            last_active is None
            or last_active["source_type"] != source_type
            or last_active["source_id"] != source_id
        ):
            raise ValidationError(
                f"برای کالای {item.name} پس از این سند حرکت دیگری ثبت شده؛ به‌جای معکوس، برگشت یا شمارش با تاریخ امروز ثبت کنید."
            )


def reverse_stock_movements_for_source(
    *,
    business: Business,
    warehouse: Warehouse,
    effective_date: datetime.date,
    source_type: str,
    source_id: int,
    bal_map: dict[int, StockBalance],
    items: Iterable[Item],
    confirm_warnings: bool = False,
) -> list[StockMovement]:
    """Fix-02: Create exact mirror reversal StockMovements and restore pre-source StockBalance snapshot."""
    ensure_source_is_latest_stock_movement(
        business=business, source_type=source_type, source_id=source_id, items=items
    )

    created_reversals: list[StockMovement] = []
    seen_item_ids: set[int] = set()
    for item in items:
        if item.item_type != Item.TYPE_GOODS or item.id in seen_item_ids:
            continue
        seen_item_ids.add(item.id)
        src_mvs = list(
            StockMovement.objects.filter(
                business=business,
                item=item,
                warehouse=warehouse,
                source_type=source_type,
                source_id=source_id,
            ).order_by("effective_date", "id")
        )
        if not src_mvs:
            continue

        first_mv = src_mvs[0]
        prev_mv = (
            StockMovement.objects.filter(
                business=business, item=item, warehouse=warehouse
            )
            .filter(
                Q(effective_date__lt=first_mv.effective_date)
                | Q(effective_date=first_mv.effective_date, id__lt=first_mv.id)
            )
            .order_by("-effective_date", "-id")
            .first()
        )
        target_qty = prev_mv.post_qty_milli if prev_mv else 0
        target_val = prev_mv.post_value_rial if prev_mv else 0
        target_uncov_qty = prev_mv.post_uncovered_qty_milli if prev_mv else 0
        target_uncov_val = prev_mv.post_uncovered_value_rial if prev_mv else 0

        if target_qty < 0:
            effective_policy = (
                item.negative_stock_policy
                if item.negative_stock_policy != Item.NEG_INHERIT
                else business.negative_inventory_policy
            )
            if effective_policy == Business.NEG_INV_BLOCK:
                raise ValidationError(
                    f"معکوس این سند موجودی کالای «{item.name}» را منفی می‌کند و سیاست موجودی منفی غیرفعال است."
                )
            if not confirm_warnings:
                raise ValidationError(
                    f"معکوس این سند موجودی کالای «{item.name}» را منفی می‌کند؛ برای ادامه تایید هشدار الزامی است."
                )

        bal = bal_map[item.id]
        running_qty = bal.qty_milli
        running_val = bal.value_rial

        for idx, orig_mv in enumerate(reversed(src_mvs)):
            mirror_dir = (
                StockMovement.DIR_OUT
                if orig_mv.direction == StockMovement.DIR_IN
                else StockMovement.DIR_IN
            )
            if mirror_dir == StockMovement.DIR_IN:
                running_qty += orig_mv.qty_milli
                running_val += orig_mv.value_rial
            else:
                running_qty -= orig_mv.qty_milli
                running_val -= orig_mv.value_rial

            is_last = idx == len(src_mvs) - 1
            if is_last:
                uncov_qty = target_uncov_qty
                uncov_val = target_uncov_val
            else:
                pre_orig_mv = src_mvs[len(src_mvs) - 2 - idx]
                uncov_qty = pre_orig_mv.post_uncovered_qty_milli
                uncov_val = pre_orig_mv.post_uncovered_value_rial

            rev_mv = StockMovement.objects.create(
                business=business,
                item=item,
                warehouse=warehouse,
                effective_date=effective_date,
                movement_type=StockMovement.TYPE_REVERSAL,
                direction=mirror_dir,
                qty_milli=orig_mv.qty_milli,
                value_rial=orig_mv.value_rial,
                post_qty_milli=running_qty,
                post_value_rial=running_val,
                post_uncovered_qty_milli=uncov_qty,
                post_uncovered_value_rial=uncov_val,
                is_provisional=False,
                source_type=f"{source_type}_reversal",
                source_id=source_id,
                source_line_id=orig_mv.id,
            )
            created_reversals.append(rev_mv)

        if running_qty != target_qty or running_val != target_val:
            raise ValidationError(
                f"بازگشت معکوس موجودی کالای «{item.name}» با وضعیت پیش از سند همخوان نیست."
            )

        bal.qty_milli = target_qty
        bal.value_rial = target_val
        bal.uncovered_negative_qty_milli = target_uncov_qty
        bal.uncovered_negative_value_rial = target_uncov_val
        bal.save(
            update_fields=[
                "qty_milli",
                "value_rial",
                "uncovered_negative_qty_milli",
                "uncovered_negative_value_rial",
            ]
        )

    return created_reversals


def next_item_code(business) -> str:
    """Next free numeric item code (1, 2, 3…), skipping codes already used (batch 3: code is optional)."""
    used = set(Item.objects.filter(business=business).values_list("code", flat=True))
    numbers = [int(c) for c in used if c.isdigit()]
    n = (max(numbers) if numbers else 0) + 1
    while str(n) in used:
        n += 1
    return str(n)

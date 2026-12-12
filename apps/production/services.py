"""Production posting: balanced P-36 journal, moving-average materials, reversal.

See docs/production-decision.md. Materials leave stock through the existing
inventory engine (moving average per warehouse, negative-stock policy of each
item); the finished product enters stock at the computed cost. Manual labor
and overhead sit in 2103 payable until a treasury payment event.
"""

from __future__ import annotations

import datetime
from fractions import Fraction

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.core.locking import acquire_posting_locks
from apps.core.models import Business, User
from apps.core.services import require_business_permission
from apps.core.types import round_half_up_abs
from apps.inventory.models import Item
from apps.inventory.services import (
    lock_stock_balances_for_items,
    record_inbound_stock,
    record_outbound_stock,
    reverse_stock_movements_for_source,
)
from apps.ledger.models import Account, JournalEntry
from apps.ledger.services import (
    JournalLineInput,
    create_subsidiary_account,
    post_journal_entry,
    reverse_journal_entry,
)
from apps.production.models import (
    BillOfMaterials,
    BomLine,
    ProductionConsumption,
    ProductionOrder,
)

PERM_PRODUCTION = "manage_settings"  # manager-only until module perms join role defaults
RULE_CODE = "P-36"
SOURCE_TYPE = "production_order"
WIP_ACCOUNT = "1109"


def _ensure_wip_account(business: Business, actor: User) -> None:
    if not Account.objects.filter(business=business, code=WIP_ACCOUNT).exists():
        create_subsidiary_account(
            business=business,
            parent_code="11",
            code=WIP_ACCOUNT,
            name="کالای در جریان ساخت",
            normal_balance=Account.BALANCE_DEBIT,
            actor=actor,
        )


def validate_bom(bom: BillOfMaterials) -> None:
    if bom.product.business_id != bom.business_id:
        raise ValidationError("محصول فرمول باید متعلق به همان کسب‌وکار باشد.")
    if bom.product.item_type != Item.TYPE_GOODS:
        raise ValidationError("فرمول ساخت فقط برای کالای تولیدی است، نه خدمت.")
    lines = list(bom.lines.select_related("material"))
    if not lines:
        raise ValidationError("فرمول ساخت دست‌کم یک مادهٔ اولیه می‌خواهد.")
    for line in lines:
        if line.material.business_id != bom.business_id:
            raise ValidationError("مادهٔ اولیه باید متعلق به همان کسب‌وکار باشد.")
        if line.material.item_type != Item.TYPE_GOODS:
            raise ValidationError(f"«{line.material.name}» خدمت است و مادهٔ اولیه نمی‌شود.")
        if line.material_id == bom.product_id:
            raise ValidationError("محصول نمی‌تواند مادهٔ اولیهٔ فرمول خودش باشد.")


def consumption_qty_milli(line: BomLine, bom: BillOfMaterials, total_qty_milli: int) -> int:
    """Material qty for total (good + abnormal waste) output, incl. standard waste."""
    exact = Fraction(line.qty_milli * total_qty_milli, bom.output_qty_milli)
    exact *= Fraction(100 + line.waste_percent, 100)
    qty = round_half_up_abs(exact)
    if line.material.is_integer_only:
        # Round up to whole units so a fractional need never under-consumes.
        qty = -(-qty // 1000) * 1000
    return qty


@transaction.atomic
def post_order(*, order: ProductionOrder, actor: User) -> JournalEntry:
    require_business_permission(
        actor, order.business, PERM_PRODUCTION, resource_type="ProductionOrder",
        resource_id=str(order.pk), action_label="post_production_order",
    )
    if order.status != ProductionOrder.STATUS_DRAFT:
        raise ValidationError("فقط کارت پیش‌نویس قابل ثبت قطعی است.")
    bom = order.bom
    validate_bom(bom)
    if order.warehouse.business_id != order.business_id:
        raise ValidationError("انبار باید متعلق به همان کسب‌وکار باشد.")

    acquire_posting_locks(business_id=order.business_id)
    lines = list(bom.lines.select_related("material").order_by("material_id"))
    total_qty = order.produced_qty_milli + order.waste_qty_milli
    items = [line.material for line in lines] + [bom.product]
    bal_map = lock_stock_balances_for_items(
        business=order.business, warehouse=order.warehouse, items=items
    )

    consumptions: list[ProductionConsumption] = []
    material_journal_lines: list[JournalLineInput] = []
    materials_cost = 0
    is_provisional = False
    for line in lines:
        qty = consumption_qty_milli(line, bom, total_qty)
        result = record_outbound_stock(
            bal=bal_map[line.material_id],
            item=line.material,
            warehouse=order.warehouse,
            effective_date=order.effective_date,
            qty_milli=qty,
            source_type=SOURCE_TYPE,
            source_id=order.pk,
            source_line_id=line.pk,
            primary_debit_account=WIP_ACCOUNT,
            primary_rule_code=RULE_CODE,
            primary_description=f"مصرف مواد تولید {bom.product.name}",
        )
        materials_cost += result.cost_rial
        is_provisional = is_provisional or result.is_provisional
        consumptions.append(
            ProductionConsumption(
                order=order, material=line.material, qty_milli=qty,
                cost_rial=result.cost_rial, is_provisional=result.is_provisional,
            )
        )
        material_journal_lines.extend(result.journal_lines())

    labor_overhead = order.labor_rial + order.overhead_rial
    total_cost = materials_cost + labor_overhead
    if total_qty > 0 and order.waste_qty_milli > 0:
        waste_cost = round_half_up_abs(
            Fraction(total_cost * order.waste_qty_milli, total_qty)
        )
    else:
        waste_cost = 0
    product_cost = total_cost - waste_cost
    unit_cost = round_half_up_abs(
        Fraction(product_cost * 1000, order.produced_qty_milli)
    )

    inbound = record_inbound_stock(
        bal=bal_map[bom.product_id],
        item=bom.product,
        warehouse=order.warehouse,
        effective_date=order.effective_date,
        qty_milli=order.produced_qty_milli,
        value_rial=product_cost,
        source_type=SOURCE_TYPE,
        source_id=order.pk,
        source_line_id=0,
    )

    _ensure_wip_account(order.business, actor)
    journal_lines: list[JournalLineInput] = []
    if labor_overhead:
        journal_lines += [
            JournalLineInput(WIP_ACCOUNT, debit=labor_overhead,
                             description="دستمزد و سربار تولید", rule_code=RULE_CODE),
            JournalLineInput("2103", credit=labor_overhead,
                             description="دستمزد و سربار پرداختنی تولید", rule_code=RULE_CODE),
        ]
    journal_lines += material_journal_lines
    if product_cost:
        journal_lines.append(
            JournalLineInput("1106", debit=product_cost,
                             description=f"رسید محصول {bom.product.name}",
                             dimension_type="item", dimension_id=bom.product_id,
                             rule_code=RULE_CODE)
        )
    if waste_cost:
        journal_lines.append(
            JournalLineInput("5102", debit=waste_cost,
                             description="ضایعات غیرعادی تولید", rule_code=RULE_CODE)
        )
    if total_cost:
        journal_lines.append(
            JournalLineInput(WIP_ACCOUNT, credit=total_cost,
                             description="بستن کالای در جریان ساخت", rule_code=RULE_CODE)
        )
    journal_lines += inbound.p17_journal_lines

    entry = post_journal_entry(
        business=order.business,
        effective_date=order.effective_date,
        description=f"کارت تولید {bom.product.name}",
        lines=journal_lines,
        actor=actor,
        source_type=SOURCE_TYPE,
        source_id=order.pk,
        rule_code=RULE_CODE,
        is_manual=False,
        idempotency_key=f"production-order-{order.pk}",
    )
    ProductionConsumption.objects.bulk_create(consumptions)
    order.status = ProductionOrder.STATUS_POSTED
    order.materials_cost_rial = materials_cost
    order.total_cost_rial = total_cost
    order.product_cost_rial = product_cost
    order.waste_cost_rial = waste_cost
    order.unit_cost_rial = unit_cost
    order.is_provisional = is_provisional
    order.journal_entry = entry
    order.posted_at = timezone.now()
    order.save(update_fields=[
        "status", "materials_cost_rial", "total_cost_rial", "product_cost_rial",
        "waste_cost_rial", "unit_cost_rial", "is_provisional", "journal_entry",
        "posted_at",
    ])
    return entry


@transaction.atomic
def reverse_order(
    *, order: ProductionOrder, actor: User, effective_date: datetime.date, reason: str
) -> JournalEntry:
    require_business_permission(
        actor, order.business, PERM_PRODUCTION, resource_type="ProductionOrder",
        resource_id=str(order.pk), action_label="reverse_production_order",
    )
    if order.status != ProductionOrder.STATUS_POSTED or order.journal_entry_id is None:
        raise ValidationError("فقط کارت ثبت‌شده قابل برگشت است.")
    acquire_posting_locks(business_id=order.business_id)
    items = [c.material for c in order.consumptions.select_related("material")]
    items.append(order.bom.product)
    bal_map = lock_stock_balances_for_items(
        business=order.business, warehouse=order.warehouse, items=items
    )
    reverse_stock_movements_for_source(
        business=order.business,
        warehouse=order.warehouse,
        effective_date=effective_date,
        source_type=SOURCE_TYPE,
        source_id=order.pk,
        bal_map=bal_map,
        items=items,
    )
    reversal = reverse_journal_entry(
        entry=order.journal_entry,
        effective_date=effective_date,
        reason=reason,
        actor=actor,
        _domain_call=True,
    )
    order.status = ProductionOrder.STATUS_REVERSED
    order.save(update_fields=["status"])
    return reversal

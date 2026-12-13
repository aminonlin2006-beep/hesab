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
from apps.inventory.models import Item, StockBalance, Warehouse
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
    OrderMaterialInput,
    OrderStationProgress,
    ProductionConsumption,
    ProductionOrder,
    PurchaseSuggestion,
    WorkStation,
)

PERM_PRODUCTION = "manage_settings"  # manager-only until module perms join role defaults
RULE_CODE = "P-36"
SOURCE_TYPE = "production_order"
WIP_ACCOUNT = "1110"  # 1109 is received cheques (review 2026-12-13)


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
        if line.substitute_id is not None:
            if line.substitute.business_id != bom.business_id:
                raise ValidationError("مادهٔ جایگزین باید متعلق به همان کسب‌وکار باشد.")
            if line.substitute.item_type != Item.TYPE_GOODS:
                raise ValidationError("مادهٔ جایگزین نمی‌تواند خدمت باشد.")
            if line.substitute_id == bom.product_id:
                raise ValidationError("محصول نمی‌تواند جایگزین مادهٔ فرمول خودش باشد.")
    # Multi-level BOM must be acyclic: product -> material -> its BOM -> ...
    def _visit(product_id: int, trail: tuple[int, ...]) -> None:
        if product_id in trail:
            raise ValidationError("فرمول ساخت چندسطحی چرخه دارد و قابل ثبت نیست.")
        child = (
            BillOfMaterials.objects.filter(
                business=bom.business, product_id=product_id, is_active=True
            )
            .exclude(pk=bom.pk)
            .first()
        )
        if child is None:
            return
        for child_line in child.lines.all():
            _visit(child_line.material_id, trail + (product_id,))

    for line in lines:
        _visit(line.material_id, (bom.product_id,))


def active_bom_for(item: Item) -> BillOfMaterials | None:
    """Active BOM of a semi-finished item, if any (multi-level component)."""
    return (
        BillOfMaterials.objects.filter(
            business_id=item.business_id, product=item, is_active=True
        )
        .order_by("id")
        .first()
    )


def _stock_qty(warehouse: Warehouse, item: Item) -> int:
    bal = StockBalance.objects.filter(warehouse=warehouse, item=item).first()
    return max(bal.qty_milli, 0) if bal else 0


def mrp_plan(
    *, bom: BillOfMaterials, planned_qty_milli: int, warehouse: Warehouse
) -> list[dict]:
    """Multi-level MRP netting: gross need, usable stock, net shortage.

    A material with its own active BOM is semi-finished: its stock is used
    first and only the net shortage is exploded into its components. Leaf
    shortages become purchase suggestions. Quantities are qty_milli.
    """
    validate_bom(bom)
    rows: dict[int, dict] = {}

    def _add(item: Item, gross: int, is_semi: bool, level: int) -> int:
        stock = _stock_qty(warehouse, item)
        net = max(gross - stock, 0)
        row = rows.setdefault(
            item.pk,
            {"item": item, "gross_qty_milli": 0, "stock_qty_milli": stock,
             "net_qty_milli": 0, "is_semi_finished": is_semi, "level": level},
        )
        row["gross_qty_milli"] += gross
        row["net_qty_milli"] = max(row["gross_qty_milli"] - stock, 0)
        row["is_semi_finished"] = row["is_semi_finished"] or is_semi
        row["level"] = min(row["level"], level)
        return net

    def _explode(current: BillOfMaterials, qty_milli: int, level: int) -> None:
        for line in current.lines.select_related("material"):
            gross = consumption_qty_milli(line, current, qty_milli)
            child_bom = active_bom_for(line.material)
            net = _add(line.material, gross, child_bom is not None, level)
            if child_bom is not None and net > 0:
                _explode(child_bom, net, level + 1)

    _explode(bom, planned_qty_milli, 1)
    plan = sorted(rows.values(), key=lambda r: (r["level"], r["item"].code))
    for row in plan:
        row["suggested_purchase_qty_milli"] = (
            0 if row["is_semi_finished"] else row["net_qty_milli"]
        )
        row["estimated_cost_rial"] = round_half_up_abs(
            Fraction(
                row["suggested_purchase_qty_milli"]
                * row["item"].default_purchase_price,
                1000,
            )
        )
    return plan


@transaction.atomic
def generate_purchase_suggestions(
    *, bom: BillOfMaterials, planned_qty_milli: int, warehouse: Warehouse,
    actor: User,
) -> list[PurchaseSuggestion]:
    require_business_permission(
        actor, bom.business, PERM_PRODUCTION, resource_type="BillOfMaterials",
        resource_id=str(bom.pk), action_label="mrp_purchase_suggestions",
    )
    suggestions = []
    for row in mrp_plan(
        bom=bom, planned_qty_milli=planned_qty_milli, warehouse=warehouse
    ):
        if row["suggested_purchase_qty_milli"] <= 0:
            continue
        suggestions.append(
            PurchaseSuggestion.objects.create(
                business=bom.business, bom=bom, warehouse=warehouse,
                material=row["item"], planned_qty_milli=planned_qty_milli,
                gross_qty_milli=row["gross_qty_milli"],
                stock_qty_milli=row["stock_qty_milli"],
                shortage_qty_milli=row["suggested_purchase_qty_milli"],
                estimated_cost_rial=row["estimated_cost_rial"],
            )
        )
    return suggestions


def record_station_progress(
    *, order: ProductionOrder, workstation: WorkStation, sequence: int,
    completion_percent: int,
) -> OrderStationProgress:
    """Equivalent units at a station = started qty x completion %."""
    started = (
        order.produced_qty_milli + order.waste_qty_milli
        + order.qc_rejected_qty_milli + order.wip_qty_milli
    )
    equivalent = round_half_up_abs(Fraction(started * completion_percent, 100))
    progress, _ = OrderStationProgress.objects.update_or_create(
        order=order, workstation=workstation,
        defaults={
            "sequence": sequence,
            "completion_percent": completion_percent,
            "equivalent_units_milli": equivalent,
        },
    )
    return progress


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

    if order.parent_order_id and order.parent_order.business_id != order.business_id:
        raise ValidationError("کارت تولید مادر باید متعلق به همان کسب‌وکار باشد.")
    if order.workstation_id and order.workstation.business_id != order.business_id:
        raise ValidationError("ایستگاه کاری باید متعلق به همان کسب‌وکار باشد.")
    if order.wip_qty_milli and not order.wip_completion_percent:
        raise ValidationError("برای نیمه‌تمام پایان دوره درصد تکمیل لازم است.")

    acquire_posting_locks(business_id=order.business_id)
    lines = list(
        bom.lines.select_related("material", "substitute").order_by("material_id")
    )
    inputs = {
        inp.bom_line_id: inp
        for inp in OrderMaterialInput.objects.filter(order=order)
    }
    # Started quantity drives material consumption (materials enter at the
    # start); equivalent units drive cost allocation (stage 2 decision).
    started_qty = (
        order.produced_qty_milli + order.waste_qty_milli
        + order.qc_rejected_qty_milli + order.wip_qty_milli
    )
    wip_equivalent = Fraction(
        order.wip_qty_milli * order.wip_completion_percent, 100
    )
    equivalent = (
        Fraction(
            order.produced_qty_milli + order.waste_qty_milli
            + order.qc_rejected_qty_milli
        )
        + wip_equivalent
    )
    effective: dict[int, tuple[Item, int, int, bool]] = {}
    items = [bom.product]
    for line in lines:
        inp = inputs.get(line.pk)
        use_sub = bool(inp and inp.use_substitute)
        if use_sub and line.substitute_id is None:
            raise ValidationError(
                f"برای «{line.material.name}» مادهٔ جایگزین تعریف نشده است."
            )
        material = line.substitute if use_sub else line.material
        standard_qty = consumption_qty_milli(line, bom, started_qty)
        if use_sub:
            standard_qty = round_half_up_abs(
                Fraction(standard_qty * line.substitute_ratio_percent, 100)
            )
            if material.is_integer_only:
                standard_qty = -(-standard_qty // 1000) * 1000
        actual_qty = (
            inp.actual_qty_milli
            if inp is not None and inp.actual_qty_milli is not None
            else standard_qty
        )
        effective[line.pk] = (material, standard_qty, actual_qty, use_sub)
        if material not in items:
            items.append(material)
    bal_map = lock_stock_balances_for_items(
        business=order.business, warehouse=order.warehouse, items=items
    )

    consumptions: list[ProductionConsumption] = []
    material_journal_lines: list[JournalLineInput] = []
    materials_cost = 0
    material_variance = 0
    is_provisional = False
    for line in lines:
        material, standard_qty, qty, use_sub = effective[line.pk]
        if qty == 0:
            consumptions.append(
                ProductionConsumption(
                    order=order, material=material, bom_line=line, qty_milli=0,
                    cost_rial=0, standard_qty_milli=standard_qty,
                    variance_rial=0, is_substitute=use_sub,
                )
            )
            continue
        result = record_outbound_stock(
            bal=bal_map[material.pk],
            item=material,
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
        variance = (
            round_half_up_abs(
                Fraction(result.cost_rial * (qty - standard_qty), qty)
            )
            if qty
            else 0
        )
        materials_cost += result.cost_rial
        material_variance += variance
        is_provisional = is_provisional or result.is_provisional
        consumptions.append(
            ProductionConsumption(
                order=order, material=material, bom_line=line, qty_milli=qty,
                cost_rial=result.cost_rial, is_provisional=result.is_provisional,
                standard_qty_milli=standard_qty, variance_rial=variance,
                is_substitute=use_sub,
            )
        )
        material_journal_lines.extend(result.journal_lines())

    # Fixed overhead absorption on normal capacity (stage 2): absorbed into
    # WIP, under/over-absorption to 5102 so the journal stays balanced.
    if (
        order.workstation_id
        and order.workstation.normal_capacity_qty_milli > 0
        and order.workstation.fixed_overhead_pool_rial > 0
    ):
        overhead_absorbed = round_half_up_abs(
            Fraction(
                order.workstation.fixed_overhead_pool_rial * equivalent,
                order.workstation.normal_capacity_qty_milli,
            )
        )
    else:
        overhead_absorbed = order.overhead_rial
    overhead_variance = order.overhead_rial - overhead_absorbed
    labor_variance = (
        order.labor_rial - order.standard_labor_rial
        if order.standard_labor_rial
        else 0
    )
    total_cost = materials_cost + order.labor_rial + overhead_absorbed

    def _share(qty: Fraction) -> int:
        if equivalent <= 0 or qty <= 0:
            return 0
        return round_half_up_abs(Fraction(total_cost) * qty / equivalent)

    waste_cost = _share(Fraction(order.waste_qty_milli))
    qc_cost = _share(Fraction(order.qc_rejected_qty_milli))
    wip_cost = _share(wip_equivalent)
    product_cost = total_cost - waste_cost - qc_cost - wip_cost
    if order.produced_qty_milli <= 0:
        # Review 2026-12-13: was a division by zero.
        raise ValidationError(
            "مقدار تولید سالم صفر است؛ کارتی که هیچ محصول سالمی ندارد ثبت نمی‌شود. "
            "مقدار سالم را وارد کنید یا کارت را حذف کنید."
        )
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
    labor_absorbed = order.labor_rial + overhead_absorbed
    if labor_absorbed:
        journal_lines.append(
            JournalLineInput(WIP_ACCOUNT, debit=labor_absorbed,
                             description="دستمزد و سربار جذب‌شدهٔ تولید",
                             rule_code=RULE_CODE)
        )
    if overhead_variance > 0:
        journal_lines.append(
            JournalLineInput("5102", debit=overhead_variance,
                             description="سربار جذب‌نشدهٔ تولید", rule_code=RULE_CODE)
        )
    elif overhead_variance < 0:
        journal_lines.append(
            JournalLineInput("5102", credit=-overhead_variance,
                             description="سربار بیش‌جذب‌شدهٔ تولید", rule_code=RULE_CODE)
        )
    payable = order.labor_rial + order.overhead_rial
    if payable:
        journal_lines.append(
            JournalLineInput("2103", credit=payable,
                             description="دستمزد و سربار پرداختنی تولید",
                             rule_code=RULE_CODE)
        )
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
    if qc_cost:
        journal_lines.append(
            JournalLineInput("5102", debit=qc_cost,
                             description="رد کنترل کیفیت تولید", rule_code=RULE_CODE)
        )
    # Close WIP except the ending semi-finished share, which stays in 1109.
    wip_close = total_cost - wip_cost
    if wip_close:
        journal_lines.append(
            JournalLineInput(WIP_ACCOUNT, credit=wip_close,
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
    order.qc_cost_rial = qc_cost
    order.wip_cost_rial = wip_cost
    order.equivalent_units_milli = round_half_up_abs(equivalent)
    order.overhead_absorbed_rial = overhead_absorbed
    order.overhead_variance_rial = overhead_variance
    order.labor_variance_rial = labor_variance
    order.material_variance_rial = material_variance
    if not order.batch_code:
        order.batch_code = f"P-{order.pk}"
    order.qc_status = (
        "passed" if order.qc_rejected_qty_milli == 0 else "partial"
    )
    order.journal_entry = entry
    order.posted_at = timezone.now()
    order.save(update_fields=[
        "status", "materials_cost_rial", "total_cost_rial", "product_cost_rial",
        "waste_cost_rial", "unit_cost_rial", "is_provisional", "journal_entry",
        "posted_at", "qc_cost_rial", "wip_cost_rial", "equivalent_units_milli",
        "overhead_absorbed_rial", "overhead_variance_rial",
        "labor_variance_rial", "material_variance_rial", "batch_code",
        "qc_status",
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

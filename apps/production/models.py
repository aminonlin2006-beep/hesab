"""Production models: BOM, BOM lines, production order (card), consumption snapshot.

Phase 8 stage 1 (docs/production-decision.md): single-level BOM, one balanced
P-36 journal per posted order, integer Rials and qty_milli everywhere.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from apps.core.models import Business
from apps.inventory.models import Item, Warehouse
from apps.ledger.models import JournalEntry


class BillOfMaterials(models.Model):
    """Single-level formula: materials needed for ``output_qty_milli`` of product."""

    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="boms")
    product = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="boms")
    name = models.CharField("نام فرمول", max_length=120, blank=True, default="")
    output_qty_milli = models.BigIntegerField("مقدار خروجی مبنا (هزارم واحد)", default=1000)
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "فرمول ساخت"
        verbose_name_plural = "فرمول‌های ساخت"
        ordering = ["product__code", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(output_qty_milli__gt=0), name="ck_bom_output_qty_pos"
            ),
        ]

    def __str__(self) -> str:
        return self.name or f"فرمول {self.product.name}"


class BomLine(models.Model):
    bom = models.ForeignKey(BillOfMaterials, on_delete=models.CASCADE, related_name="lines")
    material = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="bom_lines")
    qty_milli = models.BigIntegerField("مقدار مصرف (هزارم واحد)")
    waste_percent = models.IntegerField("ضایعات استاندارد (درصد)", default=0)

    class Meta:
        verbose_name = "ردیف فرمول ساخت"
        verbose_name_plural = "ردیف‌های فرمول ساخت"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["bom", "material"], name="uq_bom_line_material"),
            models.CheckConstraint(condition=Q(qty_milli__gt=0), name="ck_bom_line_qty_pos"),
            models.CheckConstraint(
                condition=Q(waste_percent__gte=0, waste_percent__lte=100),
                name="ck_bom_line_waste_pct",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.material.name}: {self.qty_milli}"


class ProductionOrder(models.Model):
    """Production card: planned/produced/abnormal-waste quantities and cost snapshot."""

    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_POSTED, "ثبت‌شده"),
        (STATUS_REVERSED, "برگشت‌خورده"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="production_orders"
    )
    bom = models.ForeignKey(
        BillOfMaterials, on_delete=models.PROTECT, related_name="orders"
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name="production_orders"
    )
    effective_date = models.DateField("تاریخ سند")
    planned_qty_milli = models.BigIntegerField("مقدار برنامه‌ای (هزارم واحد)", default=0)
    produced_qty_milli = models.BigIntegerField("مقدار تولید سالم (هزارم واحد)")
    waste_qty_milli = models.BigIntegerField("ضایعات غیرعادی (هزارم واحد)", default=0)
    labor_rial = models.BigIntegerField("دستمزد مستقیم دستی (ریال)", default=0)
    overhead_rial = models.BigIntegerField("سربار دستی (ریال)", default=0)
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT
    )
    materials_cost_rial = models.BigIntegerField("بهای مواد مصرفی (ریال)", default=0)
    total_cost_rial = models.BigIntegerField("بهای کل تولید (ریال)", default=0)
    product_cost_rial = models.BigIntegerField("بهای محصول سالم (ریال)", default=0)
    waste_cost_rial = models.BigIntegerField("بهای ضایعات غیرعادی (ریال)", default=0)
    unit_cost_rial = models.BigIntegerField("بهای هر واحد سالم (ریال)", default=0)
    is_provisional = models.BooleanField("بهای موقت (کسری مواد)", default=False)
    journal_entry = models.ForeignKey(
        JournalEntry,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="production_orders",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "کارت تولید"
        verbose_name_plural = "کارت‌های تولید"
        ordering = ["-effective_date", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(produced_qty_milli__gt=0), name="ck_prod_order_produced_pos"
            ),
            models.CheckConstraint(
                condition=Q(planned_qty_milli__gte=0, waste_qty_milli__gte=0),
                name="ck_prod_order_qty_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(labor_rial__gte=0, overhead_rial__gte=0),
                name="ck_prod_order_cost_nonneg",
            ),
        ]

    def __str__(self) -> str:
        return f"کارت تولید {self.pk} — {self.bom.product.name}"


class ProductionConsumption(models.Model):
    """Snapshot of one material consumption line at posting time."""

    order = models.ForeignKey(
        ProductionOrder, on_delete=models.CASCADE, related_name="consumptions"
    )
    material = models.ForeignKey(
        Item, on_delete=models.PROTECT, related_name="production_consumptions"
    )
    qty_milli = models.BigIntegerField("مقدار مصرف (هزارم واحد)")
    cost_rial = models.BigIntegerField("بهای مصرف (ریال)")
    is_provisional = models.BooleanField("بهای موقت", default=False)

    class Meta:
        verbose_name = "مصرف مواد تولید"
        verbose_name_plural = "مصرف‌های مواد تولید"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["order", "material"], name="uq_prod_consumption_material"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.material.name}: {self.qty_milli} / {self.cost_rial}"

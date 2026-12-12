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


class WorkStation(models.Model):
    """Work station with normal capacity for fixed-overhead absorption (stage 2)."""

    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="work_stations")
    name = models.CharField("نام ایستگاه کاری", max_length=120)
    normal_capacity_qty_milli = models.BigIntegerField(
        "ظرفیت معمول دوره (هزارم واحد)", default=0
    )
    fixed_overhead_pool_rial = models.BigIntegerField(
        "سربار ثابت دوره (ریال)", default=0
    )
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "ایستگاه کاری"
        verbose_name_plural = "ایستگاه‌های کاری"
        ordering = ["name", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(normal_capacity_qty_milli__gte=0, fixed_overhead_pool_rial__gte=0),
                name="ck_workstation_nonneg",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class BomLine(models.Model):
    bom = models.ForeignKey(BillOfMaterials, on_delete=models.CASCADE, related_name="lines")
    material = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="bom_lines")
    qty_milli = models.BigIntegerField("مقدار مصرف (هزارم واحد)")
    waste_percent = models.IntegerField("ضایعات استاندارد (درصد)", default=0)
    # Stage 2: approved substitute material and its usage ratio vs the
    # standard quantity (100 = same quantity). A material that itself has an
    # active BOM is a semi-finished component (multi-level BOM).
    substitute = models.ForeignKey(
        Item, on_delete=models.PROTECT, null=True, blank=True,
        related_name="bom_substitute_lines", verbose_name="مادهٔ جایگزین",
    )
    substitute_ratio_percent = models.IntegerField(
        "نسبت مصرف جایگزین (درصد)", default=100
    )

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
            models.CheckConstraint(
                condition=Q(substitute_ratio_percent__gt=0, substitute_ratio_percent__lte=1000),
                name="ck_bom_line_sub_ratio",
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
    # --- Stage 2 ---
    parent_order = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True,
        related_name="child_orders", verbose_name="کارت تولید مادر (نیم‌ساخته)",
    )
    workstation = models.ForeignKey(
        WorkStation, on_delete=models.PROTECT, null=True, blank=True,
        related_name="production_orders", verbose_name="ایستگاه کاری",
    )
    batch_code = models.CharField("کد بچ/سری محصول", max_length=64, blank=True, default="")
    qc_rejected_qty_milli = models.BigIntegerField(
        "رد کنترل کیفیت (هزارم واحد)", default=0
    )
    qc_status = models.CharField(
        "وضعیت کنترل کیفیت", max_length=16, default="pending",
        choices=[
            ("pending", "در انتظار کنترل"),
            ("passed", "قبول"),
            ("partial", "قبول جزئی"),
            ("failed", "رد"),
        ],
    )
    wip_qty_milli = models.BigIntegerField(
        "تولید نیمه‌تمام پایان دوره (هزارم واحد)", default=0
    )
    wip_completion_percent = models.IntegerField(
        "درصد تکمیل نیمه‌تمام", default=0
    )
    standard_labor_rial = models.BigIntegerField("دستمزد استاندارد (ریال)", default=0)
    standard_overhead_rial = models.BigIntegerField("سربار استاندارد (ریال)", default=0)
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT
    )
    materials_cost_rial = models.BigIntegerField("بهای مواد مصرفی (ریال)", default=0)
    total_cost_rial = models.BigIntegerField("بهای کل تولید (ریال)", default=0)
    product_cost_rial = models.BigIntegerField("بهای محصول سالم (ریال)", default=0)
    waste_cost_rial = models.BigIntegerField("بهای ضایعات غیرعادی (ریال)", default=0)
    unit_cost_rial = models.BigIntegerField("بهای هر واحد سالم (ریال)", default=0)
    is_provisional = models.BooleanField("بهای موقت (کسری مواد)", default=False)
    # Stage 2 cost snapshot: QC, ending WIP, equivalent units, variances.
    qc_cost_rial = models.BigIntegerField("بهای رد کنترل کیفیت (ریال)", default=0)
    wip_cost_rial = models.BigIntegerField("بهای نیمه‌تمام پایان دوره (ریال)", default=0)
    equivalent_units_milli = models.BigIntegerField(
        "واحد معادل تولید (هزارم واحد)", default=0
    )
    overhead_absorbed_rial = models.BigIntegerField("سربار جذب‌شده (ریال)", default=0)
    overhead_variance_rial = models.BigIntegerField("انحراف سربار (ریال)", default=0)
    labor_variance_rial = models.BigIntegerField("انحراف دستمزد (ریال)", default=0)
    material_variance_rial = models.BigIntegerField("انحراف مصرف مواد (ریال)", default=0)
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
            models.CheckConstraint(
                condition=Q(qc_rejected_qty_milli__gte=0, wip_qty_milli__gte=0),
                name="ck_prod_order_qc_wip_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(wip_completion_percent__gte=0, wip_completion_percent__lte=100),
                name="ck_prod_order_wip_completion",
            ),
            models.UniqueConstraint(
                fields=["business", "batch_code"],
                condition=~Q(batch_code=""),
                name="uq_prod_order_batch",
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
    bom_line = models.ForeignKey(
        BomLine, on_delete=models.PROTECT, null=True, blank=True,
        related_name="consumptions", verbose_name="ردیف فرمول",
    )
    qty_milli = models.BigIntegerField("مقدار مصرف (هزارم واحد)")
    cost_rial = models.BigIntegerField("بهای مصرف (ریال)")
    is_provisional = models.BooleanField("بهای موقت", default=False)
    standard_qty_milli = models.BigIntegerField("مقدار استاندارد (هزارم واحد)", default=0)
    variance_rial = models.BigIntegerField("انحراف مصرف (ریال)", default=0)
    is_substitute = models.BooleanField("مادهٔ جایگزین مصرف شد", default=False)

    class Meta:
        verbose_name = "مصرف مواد تولید"
        verbose_name_plural = "مصرف‌های مواد تولید"
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.material.name}: {self.qty_milli} / {self.cost_rial}"


class OrderMaterialInput(models.Model):
    """Stage 2 per-line choice before posting: substitute and/or actual qty."""

    order = models.ForeignKey(
        ProductionOrder, on_delete=models.CASCADE, related_name="material_inputs"
    )
    bom_line = models.ForeignKey(
        BomLine, on_delete=models.PROTECT, related_name="order_inputs"
    )
    use_substitute = models.BooleanField("استفاده از مادهٔ جایگزین", default=False)
    actual_qty_milli = models.BigIntegerField(
        "مصرف واقعی (هزارم واحد)", null=True, blank=True
    )

    class Meta:
        verbose_name = "ورودی مصرف کارت تولید"
        verbose_name_plural = "ورودی‌های مصرف کارت تولید"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["order", "bom_line"], name="uq_prod_material_input_line"
            ),
            models.CheckConstraint(
                condition=Q(actual_qty_milli__isnull=True) | Q(actual_qty_milli__gte=0),
                name="ck_prod_material_input_actual_nonneg",
            ),
        ]


class OrderStationProgress(models.Model):
    """Stage 2 station progress: completion % and equivalent units per station."""

    order = models.ForeignKey(
        ProductionOrder, on_delete=models.CASCADE, related_name="station_progress"
    )
    workstation = models.ForeignKey(
        WorkStation, on_delete=models.PROTECT, related_name="order_progress"
    )
    sequence = models.IntegerField("ترتیب ایستگاه", default=1)
    completion_percent = models.IntegerField("درصد تکمیل در ایستگاه", default=0)
    equivalent_units_milli = models.BigIntegerField(
        "واحد معادل ایستگاه (هزارم واحد)", default=0
    )

    class Meta:
        verbose_name = "پیشرفت ایستگاه تولید"
        verbose_name_plural = "پیشرفت ایستگاه‌های تولید"
        ordering = ["sequence", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["order", "workstation"], name="uq_prod_station_progress"
            ),
            models.CheckConstraint(
                condition=Q(completion_percent__gte=0, completion_percent__lte=100),
                name="ck_prod_station_completion",
            ),
        ]


class PurchaseSuggestion(models.Model):
    """Stage 2 MRP output: net shortage of a leaf material, priced for purchase."""

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="purchase_suggestions"
    )
    bom = models.ForeignKey(
        BillOfMaterials, on_delete=models.PROTECT, related_name="purchase_suggestions"
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name="purchase_suggestions"
    )
    material = models.ForeignKey(
        Item, on_delete=models.PROTECT, related_name="purchase_suggestions"
    )
    planned_qty_milli = models.BigIntegerField("مقدار تولید برنامه‌ای (هزارم واحد)")
    gross_qty_milli = models.BigIntegerField("نیاز ناخالص (هزارم واحد)")
    stock_qty_milli = models.BigIntegerField("موجودی قابل استفاده (هزارم واحد)")
    shortage_qty_milli = models.BigIntegerField("کسری و پیشنهاد خرید (هزارم واحد)")
    estimated_cost_rial = models.BigIntegerField("بهای برآوردی خرید (ریال)", default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "پیشنهاد خرید تولید"
        verbose_name_plural = "پیشنهادهای خرید تولید"
        ordering = ["-created_at", "id"]

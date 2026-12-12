"""Inventory models: Warehouse, Item, UnitConversion, StockBalance, StockMovement, StockCount."""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q

from apps.core.models import Business
from apps.ledger.models import Account, FiscalYear, JournalEntry


class Warehouse(models.Model):
    """Warehouse entity (v1 operates one active default warehouse per business)."""

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="warehouses"
    )
    name = models.CharField("نام انبار", max_length=100)
    is_active = models.BooleanField("فعال", default=True)
    is_default = models.BooleanField("پیش‌فرض", default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "انبار"
        verbose_name_plural = "انبارها"
        ordering = ["-is_default", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["business"],
                condition=Q(is_default=True),
                name="uq_warehouse_single_default_per_business",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class Item(models.Model):
    """Goods or Service master item."""

    TYPE_GOODS = "goods"
    TYPE_SERVICE = "service"
    ITEM_TYPE_CHOICES = [
        (TYPE_GOODS, "کالا"),
        (TYPE_SERVICE, "خدمت"),
    ]

    # Phase 11: VAT preparation label only — no tax is calculated or filed.
    # «نامشخص» is the explicit default so nothing is silently assumed exempt.
    TAX_UNKNOWN = "unknown"
    TAX_EXEMPT = "exempt"
    TAX_TAXABLE = "taxable"
    TAX_LABEL_CHOICES = [
        (TAX_UNKNOWN, "نامشخص"),
        (TAX_EXEMPT, "معاف"),
        (TAX_TAXABLE, "مشمول"),
    ]

    NEG_INHERIT = "inherit"
    NEG_ALLOW = "allow"
    NEG_BLOCK = "block"
    NEGATIVE_STOCK_POLICY_CHOICES = [
        (NEG_INHERIT, "پیروی از تنظیم کسب‌وکار"),
        (NEG_ALLOW, "اجازه بده"),
        (NEG_BLOCK, "اجازه نده"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="items"
    )
    item_type = models.CharField("نوع", max_length=16, choices=ITEM_TYPE_CHOICES)
    code = models.CharField("کد کالا/خدمت", max_length=32)
    barcode = models.CharField("بارکد", max_length=64, blank=True, default="")
    name = models.CharField("نام کالا/خدمت", max_length=150)
    base_unit = models.CharField("واحد پایه", max_length=32, default="عدد")
    is_integer_only = models.BooleanField("تعداد فقط صحیح", default=True)
    default_sale_price = models.BigIntegerField("قیمت فروش پیش‌فرض (ریال)", default=0)
    # Phase 3 (B-12): default purchase price, prefilled on purchase invoice lines.
    default_purchase_price = models.BigIntegerField("قیمت خرید پیش‌فرض (ریال)", default=0)
    # Batch 5-C: «نقطهٔ سفارش» — warn on the dashboard when stock falls to this (0 = off).
    reorder_point_milli = models.BigIntegerField("نقطهٔ سفارش (هزارم واحد)", default=0)
    revenue_account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        related_name="revenue_items",
        verbose_name="حساب درآمد",
    )
    tax_label = models.CharField(
        "برچسب مالیاتی",
        max_length=16,
        choices=TAX_LABEL_CHOICES,
        default=TAX_UNKNOWN,
    )
    negative_stock_policy = models.CharField(
        "سیاست موجودی منفی",
        max_length=16,
        choices=NEGATIVE_STOCK_POLICY_CHOICES,
        default=NEG_INHERIT,
    )
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "کالا/خدمت"
        verbose_name_plural = "کالاها و خدمات"
        ordering = ["code"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "code"], name="uq_item_business_code"
            ),
            models.CheckConstraint(
                condition=Q(default_sale_price__gte=0),
                name="ck_item_default_sale_price_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(default_purchase_price__gte=0),
                name="ck_item_default_purchase_price_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(tax_label__in=["unknown", "exempt", "taxable"]),
                name="ck_item_tax_label_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"

    def effective_negative_policy(self) -> str:
        if self.negative_stock_policy == self.NEG_INHERIT:
            return self.business.negative_inventory_policy
        return self.negative_stock_policy

    def clean(self) -> None:
        if self.default_sale_price is not None and self.default_sale_price < 0:
            raise ValidationError("قیمت فروش پیش‌فرض نمی‌تواند منفی باشد.")
        if self.default_purchase_price is not None and self.default_purchase_price < 0:
            raise ValidationError("قیمت خرید پیش‌فرض نمی‌تواند منفی باشد.")
        if self.revenue_account_id is not None:
            acc = self.revenue_account
            if acc.business_id != self.business_id:
                raise ValidationError("حساب درآمد باید متعلق به همان کسب‌وکار باشد.")
            if not acc.is_postable or not acc.is_active:
                raise ValidationError("حساب درآمد باید یک حساب معین فعال باشد.")
            if not (acc.code.startswith("41") or acc.code.startswith("42")):
                raise ValidationError("حساب درآمد کالا/خدمت باید از گروه ۴۱ یا ۴۲ باشد.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class UnitConversion(models.Model):
    """Alternative unit conversion to item's base_unit (factor_milli = factor * 1000)."""

    item = models.ForeignKey(
        Item, on_delete=models.PROTECT, related_name="unit_conversions"
    )
    unit_name = models.CharField("نام واحد", max_length=32)
    factor_milli = models.BigIntegerField("ضریب تبدیل (هزارم واحد پایه)")

    class Meta:
        verbose_name = "تبدیل واحد"
        verbose_name_plural = "تبدیل‌های واحد"
        constraints = [
            models.UniqueConstraint(
                fields=["item", "unit_name"], name="uq_unit_conversion_item_unit"
            ),
            models.CheckConstraint(
                condition=Q(factor_milli__gt=0),
                name="ck_unit_conversion_factor_pos",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.item.code}: {self.unit_name} ({self.factor_milli})"


class StockBalance(models.Model):
    """Row-lockable inventory balance per (business, item, warehouse)."""

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="stock_balances"
    )
    item = models.ForeignKey(
        Item, on_delete=models.PROTECT, related_name="stock_balances"
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name="stock_balances"
    )
    qty_milli = models.BigIntegerField("موجودی (هزارم واحد)", default=0)
    value_rial = models.BigIntegerField("ارزش کل (ریال)", default=0)
    last_purchase_unit_cost = models.BigIntegerField("آخرین بهای واحد خرید (ریال)", default=0)
    uncovered_negative_qty_milli = models.BigIntegerField(
        "کسری پوشش‌نیافته (هزارم واحد)", default=0
    )
    uncovered_negative_value_rial = models.BigIntegerField(
        "ارزش موقت کسری پوشش‌نیافته (ریال)", default=0
    )

    class Meta:
        verbose_name = "موجودی کالا"
        verbose_name_plural = "موجودی‌های کالا"
        constraints = [
            models.UniqueConstraint(
                fields=["business", "item", "warehouse"],
                name="uq_stock_balance_biz_item_wh",
            ),
            models.CheckConstraint(
                condition=Q(uncovered_negative_qty_milli__gte=0)
                & Q(uncovered_negative_value_rial__gte=0),
                name="ck_stock_balance_uncovered_nonneg",
            ),
            models.CheckConstraint(
                condition=(
                    Q(qty_milli__gte=0, uncovered_negative_qty_milli=0)
                    | Q(qty_milli__lt=0, uncovered_negative_qty_milli=-F("qty_milli"))
                ),
                name="ck_stock_balance_uncovered_qty_invariant",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.item.code}@{self.warehouse.name}: {self.qty_milli} / {self.value_rial}"


class ImmutableStockMovementQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("StockMovement records are immutable and cannot be updated.")

    def delete(self):
        raise ValidationError("StockMovement records are immutable and cannot be deleted.")


class ImmutableStockMovementManager(
    models.Manager.from_queryset(ImmutableStockMovementQuerySet)
):
    pass


class StockMovement(models.Model):
    """Immutable inventory subledger movement."""

    TYPE_OPENING = "opening"
    TYPE_PRIMARY = "primary"
    TYPE_NEGATIVE_REVAL = "negative_reval"
    TYPE_RETURN_DIFF = "return_diff"
    TYPE_REVERSAL = "reversal"
    MOVEMENT_TYPE_CHOICES = [
        (TYPE_OPENING, "اول دوره"),
        (TYPE_PRIMARY, "عملیاتی"),
        (TYPE_NEGATIVE_REVAL, "تعدیل بهای موقت"),
        (TYPE_RETURN_DIFF, "تفاوت برگشت"),
        (TYPE_REVERSAL, "معکوس"),
    ]

    DIR_IN = "in"
    DIR_OUT = "out"
    DIRECTION_CHOICES = [
        (DIR_IN, "ورود"),
        (DIR_OUT, "خروج"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="stock_movements"
    )
    item = models.ForeignKey(
        Item, on_delete=models.PROTECT, related_name="stock_movements"
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name="stock_movements"
    )
    effective_date = models.DateField("تاریخ مؤثر", db_index=True)
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)
    movement_type = models.CharField(
        "نوع حرکت", max_length=24, choices=MOVEMENT_TYPE_CHOICES
    )
    direction = models.CharField("جهت", max_length=8, choices=DIRECTION_CHOICES)
    qty_milli = models.BigIntegerField("تعداد (هزارم واحد)")
    value_rial = models.BigIntegerField("مبلغ (ریال)")
    post_qty_milli = models.BigIntegerField("موجودی پس از حرکت")
    post_value_rial = models.BigIntegerField("ارزش پس از حرکت")
    post_uncovered_qty_milli = models.BigIntegerField(
        "کسری پوشش‌نیافته پس از حرکت", default=0
    )
    post_uncovered_value_rial = models.BigIntegerField(
        "ارزش موقت پس از حرکت", default=0
    )
    is_provisional = models.BooleanField("بهای موقت", default=False)
    source_type = models.CharField("نوع مبدأ", max_length=64)
    source_id = models.BigIntegerField("شناسه مبدأ")
    source_line_id = models.BigIntegerField("شناسه ردیف مبدأ")

    objects = ImmutableStockMovementManager()

    class Meta:
        verbose_name = "حرکت انبار"
        verbose_name_plural = "حرکت‌های انبار"
        ordering = ["effective_date", "id"]
        indexes = [
            models.Index(
                fields=["business", "item", "effective_date", "id"],
                name="idx_stock_mv_biz_item_date",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "source_type", "source_id", "source_line_id", "movement_type"],
                name="uq_stock_movement_source",
            ),
            models.CheckConstraint(
                condition=Q(qty_milli__gte=0, value_rial__gte=0),
                name="ck_stock_movement_nonneg",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("StockMovement records are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("StockMovement records cannot be deleted.")

    def __str__(self) -> str:
        return f"{self.item.code} {self.direction} {self.qty_milli} ({self.movement_type})"


class StockCount(models.Model):
    """Physical inventory count and adjustment document (P-15 / P-16)."""

    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "معکوس‌شده"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="stock_counts"
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name="stock_counts"
    )
    fiscal_year = models.ForeignKey(
        FiscalYear, on_delete=models.PROTECT, related_name="stock_counts"
    )
    number = models.PositiveBigIntegerField("شماره شمارش", null=True, blank=True)
    effective_date = models.DateField("تاریخ شمارش", db_index=True)
    description = models.TextField("شرح", blank=True, default="سند شمارش و تعدیل انبار")
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT
    )
    journal_entry = models.ForeignKey(
        JournalEntry,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name="سند حسابداری",
    )
    idempotency_key = models.CharField(
        "کلید یکتایی", max_length=128, null=True, blank=True
    )
    payload_hash = models.CharField("هش محتوا", max_length=64, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    posted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "سند انبارگردانی"
        verbose_name_plural = "اسناد انبارگردانی"
        ordering = ["-effective_date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "fiscal_year", "number"],
                condition=Q(number__isnull=False),
                name="uq_stock_count_biz_fy_number",
            ),
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uq_stock_count_idempotency",
            ),
        ]

    def __str__(self) -> str:
        return f"شمارش {self.number or 'پیش‌نویس'} ({self.effective_date})"


class StockCountLine(models.Model):
    """Single item line in a StockCount document."""

    stock_count = models.ForeignKey(
        StockCount, on_delete=models.PROTECT, related_name="lines"
    )
    line_no = models.PositiveIntegerField("ردیف")
    item = models.ForeignKey(
        Item, on_delete=models.PROTECT, related_name="stock_count_lines"
    )
    system_qty_milli = models.BigIntegerField("موجودی سیستم", default=0)
    counted_qty_milli = models.BigIntegerField("موجودی شمارش‌شده")
    diff_qty_milli = models.BigIntegerField("اختلاف (شمارش - سیستم)", default=0)
    unit_valuation_rial = models.BigIntegerField(
        "ارزش واحد کاربر (ریال)", null=True, blank=True
    )
    movement_value_rial = models.BigIntegerField("مبلغ تعدیل (ریال)", default=0)

    class Meta:
        verbose_name = "ردیف انبارگردانی"
        verbose_name_plural = "ردیف‌های انبارگردانی"
        ordering = ["line_no", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["stock_count", "item"], name="uq_stock_count_line_item"
            ),
            models.CheckConstraint(
                condition=Q(counted_qty_milli__gte=0),
                name="ck_stock_count_counted_nonneg",
            ),
        ]


# Batch 5-C3: transfers between warehouses live in their own module (registered here).
from apps.inventory.transfer_models import StockTransfer, StockTransferLine  # noqa: E402, F401

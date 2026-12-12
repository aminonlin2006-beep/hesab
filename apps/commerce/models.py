"""Commerce models: Party, OpeningPartyBalance, Invoice, InvoiceLine."""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from apps.core.models import Business
from apps.inventory.models import Item, StockMovement, Warehouse
from apps.ledger.models import Account, FiscalYear, JournalEntry


class Party(models.Model):
    """A person (one balance, no role to choose) plus the system walk-in customer.

    is_customer / is_vendor are kept for reports and are filled automatically by the first
    document on each side (mark_party_role); a new person may have neither.
    """

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="parties"
    )
    name = models.CharField("نام شخص", max_length=150)
    is_customer = models.BooleanField("مشتری", default=True)
    is_vendor = models.BooleanField("تأمین‌کننده", default=False)
    is_system = models.BooleanField("سیستمی (مشتری متفرقه)", default=False)
    phone = models.CharField("تلفن", max_length=32, blank=True, default="")
    addresses = models.JSONField("نشانی‌ها", default=list, blank=True)
    payment_terms = models.CharField("شرایط پرداخت", max_length=100, blank=True, default="")
    group_name = models.CharField("گروه", max_length=64, blank=True, default="")
    is_active = models.BooleanField("فعال", default=True)
    merged_into = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="merged_from",
        verbose_name="ادغام‌شده در",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "شخص"
        verbose_name_plural = "اشخاص"
        ordering = ["-is_system", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["business"],
                condition=Q(is_system=True),
                name="uq_party_single_system_walkin",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        if self.merged_into_id is not None:
            if self.merged_into_id == self.pk:
                raise ValidationError("شخص نمی‌تواند در خودش ادغام شود.")
            if self.merged_into.business_id != self.business_id:
                raise ValidationError("شخص مقصد ادغام باید متعلق به همان کسب‌وکار باشد.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            orig = Party.objects.get(pk=self.pk)
            if orig.is_system and (not self.is_active or orig.name != self.name):
                raise ValidationError("تغییر نام یا غیرفعال‌سازی شخص سیستمی مجاز نیست.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.is_system:
            raise ValidationError("حذف شخص سیستمی مجاز نیست.")
        return super().delete(*args, **kwargs)


class OpeningPartyBalance(models.Model):
    """Opening balance subledger record for 1104 / 2101 (settleable in Stage 5 allocations)."""

    ACC_AR = "1104"
    ACC_AP = "2101"
    ACCOUNT_CODE_CHOICES = [
        (ACC_AR, "1104 - حساب‌های دریافتنی تجاری"),
        (ACC_AP, "2101 - حساب‌های پرداختنی تجاری"),
    ]

    DIR_DEBIT = "debit"
    DIR_CREDIT = "credit"
    DIRECTION_CHOICES = [
        (DIR_DEBIT, "بدهکار"),
        (DIR_CREDIT, "بستانکار"),
    ]

    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "معکوس‌شده"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="opening_party_balances"
    )
    party = models.ForeignKey(
        Party, on_delete=models.PROTECT, related_name="opening_balances"
    )
    account_code = models.CharField(
        "کد حساب کنترلی", max_length=16, choices=ACCOUNT_CODE_CHOICES
    )
    direction = models.CharField("ماهیت", max_length=8, choices=DIRECTION_CHOICES)
    amount_rial = models.BigIntegerField("مبلغ (ریال)")
    effective_date = models.DateField("تاریخ مؤثر")
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_POSTED
    )
    opening_batch_id = models.BigIntegerField("شناسهٔ دستهٔ اطلاعات اول دوره", db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "ماندهٔ اول دورهٔ شخص"
        verbose_name_plural = "مانده‌های اول دورهٔ اشخاص"
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(amount_rial__gt=0),
                name="ck_opening_party_bal_amount_pos",
            ),
            models.CheckConstraint(
                condition=Q(account_code__in=["1104", "2101"]),
                name="ck_opening_party_bal_account_code",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.party.name} ({self.account_code} {self.direction} {self.amount_rial})"


class Invoice(models.Model):
    """Sales, Purchase, Sales Return, and Purchase Return document."""

    TYPE_SALES = "sales"
    TYPE_PURCHASE = "purchase"
    TYPE_SALES_RETURN = "sales_return"
    TYPE_PURCHASE_RETURN = "purchase_return"
    INVOICE_TYPE_CHOICES = [
        (TYPE_SALES, "فاکتور فروش"),
        (TYPE_PURCHASE, "فاکتور خرید"),
        (TYPE_SALES_RETURN, "برگشت از فروش"),
        (TYPE_PURCHASE_RETURN, "برگشت از خرید"),
    ]

    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "معکوس‌شده"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="invoices"
    )
    fiscal_year = models.ForeignKey(
        FiscalYear, on_delete=models.PROTECT, related_name="invoices"
    )
    warehouse = models.ForeignKey(
        Warehouse,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="invoices",
    )
    invoice_type = models.CharField(
        "نوع فاکتور", max_length=24, choices=INVOICE_TYPE_CHOICES, db_index=True
    )
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True
    )
    number = models.PositiveBigIntegerField("شماره فاکتور", null=True, blank=True)
    effective_date = models.DateField("تاریخ مؤثر", db_index=True)
    party = models.ForeignKey(
        Party, on_delete=models.PROTECT, related_name="invoices"
    )
    party_snapshot = models.JSONField("اطلاعات شخص هنگام ثبت", default=dict, blank=True)
    reference_invoice = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="return_invoices",
        verbose_name="فاکتور مرجع",
    )
    invoice_discount_rial = models.BigIntegerField("تخفیف کلی (ریال)", default=0)
    direct_cost_rial = models.BigIntegerField("هزینهٔ مستقیم تأمین‌کننده (ریال)", default=0)
    refunded_direct_cost_rial = models.BigIntegerField("کرایه مسترد (ریال)", default=0)
    gross_total_rial = models.BigIntegerField("جمع ناخالص (ریال)", default=0)
    tax_total_rial = models.BigIntegerField("جمع مالیات بر ارزش افزوده (ریال)", default=0)
    net_total_rial = models.BigIntegerField("جمع خالص فاکتور (ریال)", default=0)
    total_cost_rial = models.BigIntegerField("جمع بهای تمام‌شده (ریال)", default=0)
    is_provisional_cost = models.BooleanField("دارای بهای موقت", default=False)
    description = models.TextField("شرح", blank=True, default="")
    shipping = models.JSONField("اطلاعات حمل بار", default=dict, blank=True)
    replaces = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="replaced_by",
        verbose_name="جایگزینِ فاکتور",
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
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_invoices",
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="posted_invoices",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    reversal_date = models.DateField("تاریخ معکوس", null=True, blank=True, db_index=True)

    class Meta:
        verbose_name = "فاکتور"
        verbose_name_plural = "فاکتورها"
        ordering = ["-effective_date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "fiscal_year", "invoice_type", "number"],
                condition=Q(number__isnull=False),
                name="uq_invoice_biz_fy_type_number",
            ),
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uq_invoice_idempotency_key",
            ),
            models.CheckConstraint(
                condition=Q(
                    invoice_discount_rial__gte=0,
                    direct_cost_rial__gte=0,
                    refunded_direct_cost_rial__gte=0,
                ),
                name="ck_invoice_nonneg_adjustments",
            ),
        ]

    def __str__(self) -> str:
        num = self.number if self.number is not None else "پیش‌نویس"
        return f"{self.get_invoice_type_display()} {num} ({self.party.name})"


class InvoiceLine(models.Model):
    """Single item or expense line on an Invoice."""

    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, related_name="lines"
    )
    line_no = models.PositiveIntegerField("ردیف")
    item = models.ForeignKey(
        Item,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="invoice_lines",
    )
    item_snapshot = models.JSONField("تصویر کالا/خدمت", default=dict, blank=True)
    # Phase 11: label frozen at posting time; later item edits never rewrite
    # past reports. Expense lines (no item) stay «نامشخص».
    tax_label_snapshot = models.CharField(
        "برچسب مالیاتی هنگام ثبت",
        max_length=16,
        choices=Item.TAX_LABEL_CHOICES,
        default=Item.TAX_UNKNOWN,
    )
    expense_account = models.ForeignKey(
        Account,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="purchase_expense_lines",
        verbose_name="حساب هزینه",
    )
    qty_milli = models.BigIntegerField("تعداد (هزارم واحد پایه)")
    unit_price_rial = models.BigIntegerField("قیمت واحد (ریال)")
    # Fix-25: quantity and price exactly as entered, in the unit chosen on the line
    # (item_snapshot["unit_name"]); qty_milli above stays in the base unit for stock.
    # 0 on rows saved before Fix-25 (posted rows are immutable, so never backfilled).
    qty_in_unit_milli = models.BigIntegerField("تعداد به واحد ردیف (هزارم)", default=0)
    unit_price_in_unit_rial = models.BigIntegerField("قیمت هر واحد ردیف (ریال)", default=0)
    gross_amount_rial = models.BigIntegerField("مبلغ ناخالص (ریال)", default=0)
    line_discount_rial = models.BigIntegerField("تخفیف ردیف (ریال)", default=0)
    allocated_invoice_discount_rial = models.BigIntegerField(
        "سهم تخفیف کلی (ریال)", default=0
    )
    allocated_direct_cost_rial = models.BigIntegerField(
        "سهم هزینه مستقیم (ریال)", default=0
    )
    net_amount_rial = models.BigIntegerField("مبلغ خالص ردیف (ریال)", default=0)
    tax_rate_percent_snapshot = models.PositiveSmallIntegerField(
        "نرخ مالیات هنگام ثبت (درصد)", default=0
    )
    tax_amount_rial = models.BigIntegerField("مالیات ردیف (ریال)", default=0)
    total_cost_rial = models.BigIntegerField("بهای تمام‌شده اولیه (ریال)", default=0)
    is_provisional_cost = models.BooleanField("بهای موقت", default=False)
    provisional_uncovered_qty_milli = models.BigIntegerField(
        "تعداد پوشش‌نیافته موقت", default=0
    )
    reference_line = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="return_lines",
    )
    description = models.CharField("شرح ردیف", max_length=255, blank=True, default="")

    class Meta:
        verbose_name = "ردیف فاکتور"
        verbose_name_plural = "ردیف‌های فاکتور"
        ordering = ["line_no", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    qty_milli__gt=0,
                    unit_price_rial__gte=0,
                    line_discount_rial__gte=0,
                ),
                name="ck_invoice_line_positive_qty_nonneg_price",
            ),
            models.CheckConstraint(
                condition=Q(tax_label_snapshot__in=["unknown", "exempt", "taxable"]),
                name="ck_invoice_line_tax_label_valid",
            ),
        ]

    @property
    def uses_alt_unit(self) -> bool:
        factor = (self.item_snapshot or {}).get("factor_milli") or 1000
        return factor != 1000 and self.qty_in_unit_milli > 0

    @property
    def display_unit(self) -> str:
        snap = self.item_snapshot or {}
        if self.uses_alt_unit:
            return snap.get("unit_name", "")
        return snap.get("base_unit", "") or (self.item.base_unit if self.item_id else "")

    @property
    def display_qty_milli(self) -> int:
        return self.qty_in_unit_milli if self.uses_alt_unit else self.qty_milli

    @property
    def display_unit_price_rial(self) -> int:
        return self.unit_price_in_unit_rial if self.uses_alt_unit else self.unit_price_rial

    @property
    def final_total_cost_rial(self) -> int:
        """Initial cost plus active P-17 ProvisionalCostSettlement diffs (Fix-02)."""
        active_diff = sum(
            s.diff_rial
            for s in self.provisional_settlements.filter(
                status=ProvisionalCostSettlement.STATUS_ACTIVE
            )
        )
        return int(self.total_cost_rial) + int(active_diff)

    @property
    def remaining_uncovered_qty_milli(self) -> int:
        """Uncovered provisional quantity minus active P-17 settlements (Fix-02)."""
        settled_qty = sum(
            s.qty_milli
            for s in self.provisional_settlements.filter(
                status=ProvisionalCostSettlement.STATUS_ACTIVE
            )
        )
        return max(0, int(self.provisional_uncovered_qty_milli) - int(settled_qty))

    def __str__(self) -> str:
        label = self.item.name if self.item_id else (self.expense_account.name if self.expense_account_id else self.description)
        return f"ردیف {self.line_no}: {label}"


class VatParameter(models.Model):
    """Yearly VAT rate for one business; never hard-coded in calculation.

    Default 10% is the 1405 general rate (VAT Act art. 7: 9% + 1 point from
    the 1405 budget law, verified against the budget text in the tax
    regulations system; the component split is unverified). Edit per year
    when the budget changes the rate.
    """

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="vat_parameters"
    )
    year = models.PositiveIntegerField("سال شمسی")
    rate_percent = models.PositiveSmallIntegerField("نرخ مالیات (درصد)", default=10)

    class Meta:
        verbose_name = "پارامتر مالیات بر ارزش افزوده"
        verbose_name_plural = "پارامترهای مالیات بر ارزش افزوده"
        constraints = [
            models.UniqueConstraint(
                fields=["business", "year"], name="uq_vat_parameter_business_year"
            ),
            models.CheckConstraint(
                condition=Q(rate_percent__lte=100), name="ck_vat_rate_percent_range"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.year}: {self.rate_percent}%"


class ProvisionalCostSettlement(models.Model):
    """Tracks P-17 revaluation adjustments against provisional sales InvoiceLines (Fix-02)."""

    STATUS_ACTIVE = "active"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_ACTIVE, "فعال"),
        (STATUS_REVERSED, "معکوس‌شده"),
    ]
    KIND_P17 = "p17"
    KIND_RETURNED = "returned"
    KIND_CHOICES = [
        (KIND_P17, "تعدیل بهای موقت"),
        (KIND_RETURNED, "برگشت فروش"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="provisional_settlements"
    )
    sale_line = models.ForeignKey(
        InvoiceLine, on_delete=models.PROTECT, related_name="provisional_settlements"
    )
    source_movement = models.ForeignKey(
        StockMovement, on_delete=models.PROTECT, related_name="provisional_settlements"
    )
    kind = models.CharField(
        "نوع تسویه", max_length=16, choices=KIND_CHOICES, default=KIND_P17, db_index=True
    )
    qty_milli = models.BigIntegerField("مقدار پوشش‌داده‌شده (هزارم واحد)")
    diff_rial = models.BigIntegerField("تفاوت بهای تعدیل (ریال)")
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "تسویهٔ بهای موقت"
        verbose_name_plural = "تسویه‌های بهای موقت"
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(qty_milli__gt=0),
                name="ck_prov_settlement_qty_pos",
            ),
        ]

    def __str__(self) -> str:
        return f"Settlement #{self.id}: line {self.sale_line_id} diff={self.diff_rial} ({self.status})"


# Batch 5-C2: revocable read-only public links live in their own module (registered here).
from apps.commerce.public_links import PublicLink  # noqa: E402, F401

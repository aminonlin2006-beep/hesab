"""Treasury models: FinancialAccount, CashMovement, OpeningBatch, CashTransaction, Allocation."""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from apps.commerce.models import Party
from apps.core.models import Business
from apps.inventory.models import Item, Warehouse
from apps.ledger.models import Account, FiscalYear, JournalEntry


class FinancialAccount(models.Model):
    """Cash box or Bank account."""

    TYPE_CASH = "cash"
    TYPE_BANK = "bank"
    ACCOUNT_TYPE_CHOICES = [
        (TYPE_CASH, "صندوق"),
        (TYPE_BANK, "حساب بانکی"),
    ]

    NEG_BLOCK = "block"
    NEG_ALLOW_WITH_WARNING = "allow_with_warning"
    NEGATIVE_BALANCE_POLICY_CHOICES = [
        (NEG_BLOCK, "اجازه نده"),
        (NEG_ALLOW_WITH_WARNING, "اجازه بده با هشدار"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="financial_accounts"
    )
    account_type = models.CharField(
        "نوع حساب", max_length=16, choices=ACCOUNT_TYPE_CHOICES
    )
    name = models.CharField("عنوان صندوق/بانک", max_length=150)
    account_number = models.CharField("شماره حساب/کارت", max_length=64, blank=True, default="")
    negative_balance_policy = models.CharField(
        "سیاست مانده منفی",
        max_length=24,
        choices=NEGATIVE_BALANCE_POLICY_CHOICES,
        default=NEG_BLOCK,
    )
    is_active = models.BooleanField("فعال", default=True)
    # Batch 5-B: «تنخواه‌گردان» is a cash box (GL 1101) held by a person; reported on its own.
    is_petty_cash = models.BooleanField("تنخواه‌گردان", default=False)
    holder_name = models.CharField("تنخواه‌دار", max_length=150, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "حساب مالی (صندوق/بانک)"
        verbose_name_plural = "حساب‌های مالی (صندوق و بانک)"
        ordering = ["account_type", "name"]

    def __str__(self) -> str:
        return f"{self.get_account_type_display()}: {self.name}"

    def masked_account_number(self, *, can_view_full: bool = False) -> str:
        num = (self.account_number or "").strip()
        if not num:
            return "—"
        if can_view_full or len(num) <= 4:
            return num
        return f"{'*' * max(4, len(num) - 4)}{num[-4:]}"


class ImmutableCashMovementQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("CashMovement records are immutable and cannot be updated.")

    def delete(self):
        raise ValidationError("CashMovement records are immutable and cannot be deleted.")


class ImmutableCashMovementManager(
    models.Manager.from_queryset(ImmutableCashMovementQuerySet)
):
    pass


class CashMovement(models.Model):
    """Immutable cash/bank subledger movement."""

    BUCKET_SETTLED = "settled"
    BUCKET_IN_TRANSIT = "in_transit"
    BUCKET_CHOICES = [
        (BUCKET_SETTLED, "قطعی"),
        (BUCKET_IN_TRANSIT, "در راه"),
    ]

    DIR_IN = "in"
    DIR_OUT = "out"
    DIRECTION_CHOICES = [
        (DIR_IN, "ورود"),
        (DIR_OUT, "خروج"),
    ]

    METHOD_CASH = "cash"
    METHOD_POS = "pos"
    METHOD_BANK_TRANSFER = "bank_transfer"
    METHOD_OTHER = "other"
    METHOD_OPENING = "opening"
    METHOD_CHOICES = [
        (METHOD_CASH, "نقد"),
        (METHOD_POS, "کارت‌خوان"),
        (METHOD_BANK_TRANSFER, "انتقال بانکی"),
        (METHOD_OTHER, "سایر"),
        (METHOD_OPENING, "اول دوره"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="cash_movements"
    )
    financial_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="cash_movements"
    )
    bucket = models.CharField(
        "سرفصل", max_length=16, choices=BUCKET_CHOICES, default=BUCKET_SETTLED
    )
    effective_date = models.DateField("تاریخ مؤثر", db_index=True)
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)
    direction = models.CharField("جهت", max_length=8, choices=DIRECTION_CHOICES)
    amount_rial = models.BigIntegerField("مبلغ (ریال)")
    method = models.CharField("روش", max_length=24, choices=METHOD_CHOICES)
    source_type = models.CharField("نوع مبدأ", max_length=64)
    source_id = models.BigIntegerField("شناسه مبدأ")
    source_line_id = models.BigIntegerField("شناسه ردیف مبدأ")

    objects = ImmutableCashMovementManager()

    class Meta:
        verbose_name = "گردش وجه"
        verbose_name_plural = "گردش‌های وجه"
        ordering = ["effective_date", "id"]
        indexes = [
            models.Index(
                fields=["financial_account", "bucket", "effective_date", "id"],
                name="idx_cash_mv_acct_bucket_date",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "source_type", "source_id", "source_line_id"],
                name="uq_cash_movement_source",
            ),
            models.CheckConstraint(
                condition=Q(amount_rial__gt=0),
                name="ck_cash_movement_amount_pos",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("CashMovement records are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("CashMovement records cannot be deleted.")

    def __str__(self) -> str:
        return f"{self.financial_account.name} {self.direction} {self.amount_rial}"


class OpeningBatch(models.Model):
    """Single unified opening-balance batch per business (P-18)."""

    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "معکوس‌شده"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="opening_batches"
    )
    fiscal_year = models.ForeignKey(
        FiscalYear, on_delete=models.PROTECT, related_name="opening_batches"
    )
    effective_date = models.DateField("تاریخ اول دوره")
    description = models.TextField("شرح", blank=True, default="سند افتتاحیه شروع کار")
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
    equity_account_code = models.CharField(
        "حساب مقابل سرمایه/اول دوره", max_length=16, default="3101"
    )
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
    reversal_date = models.DateField("تاریخ معکوس", null=True, blank=True, db_index=True)

    class Meta:
        verbose_name = "دستهٔ اطلاعات اول دوره"
        verbose_name_plural = "دسته‌های اطلاعات اول دوره"
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business"],
                condition=Q(status="posted"),
                name="uq_opening_batch_single_posted_per_business",
            ),
        ]

    def __str__(self) -> str:
        return f"اطلاعات اول دورهٔ {self.business.name} ({self.get_status_display()})"


class OpeningBatchLine(models.Model):
    """Single line in an OpeningBatch (cash/bank, party, goods inventory, or other non-control account)."""

    KIND_CASH_BANK = "cash_bank"
    KIND_PARTY = "party"
    KIND_INVENTORY = "inventory"
    KIND_OTHER_ACCOUNT = "other_account"
    LINE_KIND_CHOICES = [
        (KIND_CASH_BANK, "صندوق / بانک"),
        (KIND_PARTY, "شخص (۱۱۰۴/۲۱۰۱)"),
        (KIND_INVENTORY, "موجودی کالا (۱۱۰۶)"),
        (KIND_OTHER_ACCOUNT, "سایر حساب‌های غیرکنترلی"),
    ]

    DIR_DEBIT = "debit"
    DIR_CREDIT = "credit"
    DIRECTION_CHOICES = [
        (DIR_DEBIT, "بدهکار"),
        (DIR_CREDIT, "بستانکار"),
    ]

    batch = models.ForeignKey(
        OpeningBatch, on_delete=models.PROTECT, related_name="lines"
    )
    line_no = models.PositiveIntegerField("ردیف")
    line_kind = models.CharField("نوع ردیف", max_length=24, choices=LINE_KIND_CHOICES)
    financial_account = models.ForeignKey(
        FinancialAccount, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    party = models.ForeignKey(
        Party, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    party_account_code = models.CharField(
        "حساب شخص", max_length=16, blank=True, default=""
    )
    item = models.ForeignKey(
        Item, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    warehouse = models.ForeignKey(
        Warehouse, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    qty_milli = models.BigIntegerField("تعداد (هزارم واحد)", default=0)
    account = models.ForeignKey(
        Account, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    direction = models.CharField("ماهیت", max_length=8, choices=DIRECTION_CHOICES)
    amount_rial = models.BigIntegerField("مبلغ (ریال)")
    description = models.CharField("شرح", max_length=255, blank=True, default="")

    class Meta:
        verbose_name = "ردیف اطلاعات اول دوره"
        verbose_name_plural = "ردیف‌های اطلاعات اول دوره"
        ordering = ["line_no", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(amount_rial__gt=0),
                name="ck_opening_batch_line_amount_pos",
            ),
        ]


class CashTransaction(models.Model):
    """Treasury operational document (P-08..P-14, P-22, P-23, P-24)."""

    TX_RECEIPT = "receipt"
    TX_PAYMENT = "payment"
    TX_EXPENSE_CASH = "expense_cash"
    TX_EXPENSE_ACCRUED = "expense_accrued"
    TX_TRANSFER = "transfer"
    TX_POS_SETTLEMENT = "pos_settlement"
    TX_OWNER_DRAW = "owner_draw"
    TX_OWNER_CONTRIBUTION = "owner_contribution"
    TX_CUSTOMER_REFUND = "customer_refund"
    TX_VENDOR_REFUND = "vendor_refund"
    TX_FREE_CASH_ENTRY = "free_cash_entry"
    TX_OTHER_INCOME = "other_income"
    TX_TYPE_CHOICES = [
        (TX_RECEIPT, "دریافت از مشتری"),
        (TX_PAYMENT, "پرداخت به تأمین‌کننده"),
        (TX_EXPENSE_CASH, "هزینه نقدی/بانکی"),
        (TX_EXPENSE_ACCRUED, "هزینه پرداخت‌نشده"),
        (TX_TRANSFER, "انتقال وجه"),
        (TX_POS_SETTLEMENT, "واریز کارت‌خوان از وجوه در راه"),
        (TX_OWNER_DRAW, "برداشت مالک"),
        (TX_OWNER_CONTRIBUTION, "آورده مالک"),
        (TX_CUSTOMER_REFUND, "استرداد وجه به مشتری"),
        (TX_VENDOR_REFUND, "دریافت استرداد از تأمین‌کننده"),
        (TX_FREE_CASH_ENTRY, "سند وجه با حساب مقابل آزاد"),
        (TX_OTHER_INCOME, "درآمد متفرقه"),
    ]

    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "معکوس‌شده"),
    ]

    METHOD_CASH = "cash"
    METHOD_POS = "pos"
    METHOD_BANK_TRANSFER = "bank_transfer"
    METHOD_OTHER = "other"
    METHOD_CHOICES = [
        (METHOD_CASH, "نقد"),
        (METHOD_POS, "کارت‌خوان"),
        (METHOD_BANK_TRANSFER, "انتقال بانکی"),
        (METHOD_OTHER, "سایر"),
    ]

    FREE_IN = "in"
    FREE_OUT = "out"
    FREE_DIRECTION_CHOICES = [
        ("", "—"),
        (FREE_IN, "ورود وجه (دریافت)"),
        (FREE_OUT, "خروج وجه (پرداخت)"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="cash_transactions"
    )
    fiscal_year = models.ForeignKey(
        FiscalYear, on_delete=models.PROTECT, related_name="cash_transactions"
    )
    tx_type = models.CharField("نوع تراکنش", max_length=24, choices=TX_TYPE_CHOICES, db_index=True)
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True
    )
    number = models.PositiveBigIntegerField("شمارهٔ سند دریافت و پرداخت", null=True, blank=True)
    effective_date = models.DateField("تاریخ مؤثر", db_index=True)
    amount_rial = models.BigIntegerField("مبلغ (ریال)")
    fee_rial = models.BigIntegerField("کارمزد (ریال)", default=0)
    free_direction = models.CharField(
        "جهت سند آزاد (P-24)",
        max_length=8,
        choices=FREE_DIRECTION_CHOICES,
        blank=True,
        default="",
    )
    method = models.CharField(
        "روش پرداخت/دریافت", max_length=24, choices=METHOD_CHOICES, default=METHOD_CASH
    )
    financial_account = models.ForeignKey(
        FinancialAccount,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="transactions",
        verbose_name="حساب مالی مبدأ/اصلی",
    )
    destination_financial_account = models.ForeignKey(
        FinancialAccount,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="incoming_transfers",
        verbose_name="حساب مالی مقصد (انتقال)",
    )
    party = models.ForeignKey(
        Party,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="cash_transactions",
        verbose_name="شخص",
    )
    contra_account = models.ForeignKey(
        Account,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="cash_transactions",
        verbose_name="حساب مقابل",
    )
    description = models.TextField("شرح", blank=True, default="")
    negative_balance_warning_acknowledged = models.BooleanField(
        "تأیید هشدار مانده منفی", default=False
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
        related_name="created_cash_transactions",
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="posted_cash_transactions",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    reversal_date = models.DateField("تاریخ معکوس", null=True, blank=True, db_index=True)

    class Meta:
        verbose_name = "سند دریافت و پرداخت"
        verbose_name_plural = "اسناد دریافت و پرداخت"
        ordering = ["-effective_date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "fiscal_year", "tx_type", "number"],
                condition=Q(number__isnull=False),
                name="uq_cashtx_biz_fy_type_number",
            ),
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uq_cashtx_idempotency_key",
            ),
            models.CheckConstraint(
                condition=Q(amount_rial__gt=0, fee_rial__gte=0),
                name="ck_cashtx_positive_amount_nonneg_fee",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_tx_type_display()} {self.number or 'پیش‌نویس'} ({self.amount_rial})"


class NonDeletableAllocationQuerySet(models.QuerySet):
    def delete(self):
        raise ValidationError("Allocation records cannot be physically deleted; release them instead.")


class AllocationManager(models.Manager.from_queryset(NonDeletableAllocationQuerySet)):
    pass


class Allocation(models.Model):
    """Two-way settlement allocation (never physically deleted; release via status='released')."""

    SOURCE_CASH_TX = "cash_tx"
    SOURCE_RETURN_CREDIT = "return_credit"
    SOURCE_OPENING_BALANCE_CREDIT = "opening_balance_credit"
    SOURCE_PARTY_ADJUSTMENT = "party_adjustment"
    SOURCE_CHEQUE_IN = "cheque_in"
    SOURCE_CHEQUE_OUT = "cheque_out"
    SOURCE_TYPE_CHOICES = [
        (SOURCE_CASH_TX, "دریافت / پرداخت"),
        (SOURCE_RETURN_CREDIT, "اعتبار برگشت"),
        (SOURCE_OPENING_BALANCE_CREDIT, "مانده اول دوره بستانکار/بدهکار"),
        (SOURCE_PARTY_ADJUSTMENT, "اصلاح حساب اشخاص"),
        (SOURCE_CHEQUE_IN, "چک دریافتی"),
        (SOURCE_CHEQUE_OUT, "چک پرداختی یا خرج‌شده"),
    ]

    TARGET_INVOICE = "invoice"
    TARGET_OPENING_BALANCE = "opening_balance"
    TARGET_REFUND = "refund"
    TARGET_ACCRUED_EXPENSE = "accrued_expense"
    TARGET_PARTY_ADJUSTMENT = "party_adjustment"
    TARGET_TYPE_CHOICES = [
        (TARGET_INVOICE, "فاکتور"),
        (TARGET_OPENING_BALANCE, "مانده اول دوره شخص"),
        (TARGET_REFUND, "استرداد وجه"),
        (TARGET_ACCRUED_EXPENSE, "هزینه پرداخت‌نشده"),
        (TARGET_PARTY_ADJUSTMENT, "اصلاح حساب اشخاص"),
    ]

    STATUS_ACTIVE = "active"
    STATUS_RELEASED = "released"
    STATUS_CHOICES = [
        (STATUS_ACTIVE, "فعال"),
        (STATUS_RELEASED, "آزادشده"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="allocations"
    )
    source_type = models.CharField("نوع مبدأ", max_length=32, choices=SOURCE_TYPE_CHOICES)
    source_id = models.BigIntegerField("شناسه مبدأ", db_index=True)
    target_type = models.CharField("نوع مقصد", max_length=32, choices=TARGET_TYPE_CHOICES)
    target_id = models.BigIntegerField("شناسه مقصد", db_index=True)
    amount_rial = models.BigIntegerField("مبلغ تسویه (ریال)")
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True
    )
    released_at = models.DateTimeField("زمان آزادسازی", null=True, blank=True)
    release_reason = models.TextField("دلیل آزادسازی", blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = AllocationManager()

    class Meta:
        verbose_name = "تسویه"
        verbose_name_plural = "تسویه‌ها"
        ordering = ["id"]
        indexes = [
            models.Index(fields=["business", "source_type", "source_id", "status"], name="idx_alloc_source"),
            models.Index(fields=["business", "target_type", "target_id", "status"], name="idx_alloc_target"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(amount_rial__gt=0),
                name="ck_allocation_amount_pos",
            ),
        ]

    def delete(self, *args, **kwargs):
        raise ValidationError("Allocation records cannot be physically deleted; release them instead.")

    def __str__(self) -> str:
        return f"{self.source_type}:{self.source_id} -> {self.target_type}:{self.target_id} ({self.amount_rial})"


class PartyAdjustment(models.Model):
    """P-25: Party balance adjustment document (increase/decrease 1104 or 2101)."""

    DIR_INCREASE = "increase"
    DIR_DECREASE = "decrease"
    DIR_CHOICES = [
        (DIR_INCREASE, "افزایندهٔ ماندهٔ شخص"),
        (DIR_DECREASE, "کاهندهٔ ماندهٔ شخص"),
    ]

    ACCOUNT_AR = "1104"
    ACCOUNT_AP = "2101"
    ACCOUNT_CHOICES = [
        (ACCOUNT_AR, "حساب‌های دریافتنی (۱۱۰۴)"),
        (ACCOUNT_AP, "حساب‌های پرداختنی (۲۱۰۱)"),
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
        Business, on_delete=models.PROTECT, related_name="party_adjustments"
    )
    fiscal_year = models.ForeignKey(
        FiscalYear, on_delete=models.PROTECT, related_name="party_adjustments"
    )
    party = models.ForeignKey(
        Party, on_delete=models.PROTECT, related_name="adjustments", verbose_name="شخص"
    )
    account_code = models.CharField(
        "حساب کنترلی شخص", max_length=16, choices=ACCOUNT_CHOICES, default=ACCOUNT_AR
    )
    direction = models.CharField("جهت تعدیل", max_length=16, choices=DIR_CHOICES)
    contra_account = models.ForeignKey(
        Account, on_delete=models.PROTECT, related_name="party_adjustments", verbose_name="حساب مقابل"
    )
    amount_rial = models.BigIntegerField("مبلغ (ریال)")
    effective_date = models.DateField("تاریخ مؤثر", db_index=True)
    number = models.PositiveBigIntegerField("شماره سند تعدیل", null=True, blank=True)
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True
    )
    description = models.TextField("شرح", blank=True, default="")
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
        related_name="created_party_adjustments",
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="posted_party_adjustments",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    reversal_date = models.DateField("تاریخ معکوس", null=True, blank=True, db_index=True)

    class Meta:
        verbose_name = "اصلاح حساب اشخاص"
        verbose_name_plural = "اسناد اصلاح حساب اشخاص"
        ordering = ["-effective_date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "fiscal_year", "number"],
                condition=Q(number__isnull=False),
                name="uq_partyadj_biz_fy_number",
            ),
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uq_partyadj_idempotency_key",
            ),
            models.CheckConstraint(
                condition=Q(amount_rial__gt=0),
                name="ck_partyadj_positive_amount",
            ),
        ]

    def __str__(self) -> str:
        return f"تعدیل {self.number or 'پیش‌نویس'} ({self.party.name} - {self.amount_rial})"


# Batch 5-B: cheques and cash counts live in their own module (registered here).
from apps.treasury.cheque_models import CashCount, Cheque, ChequeEvent  # noqa: E402, F401

"""Ledger models: FiscalYear, Account, JournalEntry, JournalLine."""

from __future__ import annotations

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateRangeField, RangeOperators
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Func, Q, Value

from apps.core.models import Business


class FiscalYear(models.Model):
    """Accounting fiscal year with non-overlapping date range per business."""

    STATUS_OPEN = "open"
    STATUS_CLOSED = "closed"
    STATUS_CHOICES = [
        (STATUS_OPEN, "باز"),
        (STATUS_CLOSED, "بسته"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="fiscal_years"
    )
    name = models.CharField("عنوان سال مالی", max_length=64)
    start_date = models.DateField("تاریخ شروع")
    end_date = models.DateField("تاریخ پایان")
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_OPEN
    )
    closing_entry = models.ForeignKey(
        "JournalEntry",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name="سند بستن",
    )
    opening_entry = models.ForeignKey(
        "JournalEntry",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name="سند افتتاحیه",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "سال مالی"
        verbose_name_plural = "سال‌های مالی"
        ordering = ["-start_date", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(start_date__lte=F("end_date")),
                name="ck_fiscal_year_date_order",
            ),
            ExclusionConstraint(
                name="excl_fiscal_year_non_overlapping",
                expressions=[
                    (F("business"), RangeOperators.EQUAL),
                    (
                        Func(
                            F("start_date"),
                            F("end_date"),
                            Value("[]"),
                            function="daterange",
                            output_field=DateRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.business.name})"

    def clean(self) -> None:
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError("تاریخ شروع سال مالی باید کوچک‌تر یا مساوی تاریخ پایان باشد.")


class Account(models.Model):
    """3-level Chart of Accounts (1=Group, 2=General/Kol, 3=Subsidiary/Moein)."""

    LEVEL_GROUP = 1
    LEVEL_GENERAL = 2
    LEVEL_SUBSIDIARY = 3
    LEVEL_CHOICES = [
        (LEVEL_GROUP, "گروه"),
        (LEVEL_GENERAL, "کل"),
        (LEVEL_SUBSIDIARY, "معین"),
    ]

    BALANCE_DEBIT = "debit"
    BALANCE_CREDIT = "credit"
    NORMAL_BALANCE_CHOICES = [
        (BALANCE_DEBIT, "بدهکار"),
        (BALANCE_CREDIT, "بستانکار"),
    ]

    DIM_NONE = "none"
    DIM_PARTY = "party"
    DIM_CASH_ACCOUNT = "cash_account"
    DIM_BANK_ACCOUNT = "bank_account"
    DIM_ITEM = "item"
    CONTROL_DIMENSION_CHOICES = [
        (DIM_NONE, "بدون تفصیلی اجباری"),
        (DIM_PARTY, "شخص"),
        (DIM_CASH_ACCOUNT, "صندوق"),
        (DIM_BANK_ACCOUNT, "حساب بانکی"),
        (DIM_ITEM, "کالا"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="accounts"
    )
    code = models.CharField("کد حساب", max_length=16)
    name = models.CharField("نام حساب", max_length=150)
    level = models.PositiveSmallIntegerField("سطح", choices=LEVEL_CHOICES)
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="children",
        verbose_name="حساب والد",
    )
    normal_balance = models.CharField(
        "ماهیت", max_length=8, choices=NORMAL_BALANCE_CHOICES
    )
    is_postable = models.BooleanField("قابل ثبت", default=False)
    control_dimension_type = models.CharField(
        "تفصیلی کنترلی",
        max_length=24,
        choices=CONTROL_DIMENSION_CHOICES,
        default=DIM_NONE,
    )
    is_system = models.BooleanField("حساب سیستمی", default=False)
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "حساب"
        verbose_name_plural = "جدول حساب‌ها"
        ordering = ["code"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "code"], name="uq_account_business_code"
            ),
            models.CheckConstraint(
                condition=(
                    Q(level=3, is_postable=True)
                    | Q(level__in=[1, 2], is_postable=False)
                ),
                name="ck_account_postable_level3_only",
            ),
            models.CheckConstraint(
                condition=(
                    Q(level=1, parent__isnull=True)
                    | Q(level__in=[2, 3], parent__isnull=False)
                ),
                name="ck_account_parent_by_level",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"

    def clean(self) -> None:
        expected_postable = self.level == self.LEVEL_SUBSIDIARY
        if self.is_postable != expected_postable:
            raise ValidationError("فقط حساب‌های سطح ۳ (معین) قابل ثبت هستند.")
        if self.level == self.LEVEL_GROUP and self.parent_id is not None:
            raise ValidationError("حساب سطح گروه نباید والد داشته باشد.")
        if self.level in (self.LEVEL_GENERAL, self.LEVEL_SUBSIDIARY):
            if self.parent_id is None:
                raise ValidationError("حساب کل و معین باید والد داشته باشند.")
            if self.parent.business_id != self.business_id:
                raise ValidationError("حساب والد باید متعلق به همان کسب‌وکار باشد.")
            if self.parent.level != self.level - 1:
                raise ValidationError("سطح حساب والد با سطح این حساب همخوان نیست.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            orig = Account.objects.get(pk=self.pk)
            if orig.is_system and orig.code != self.code:
                raise ValidationError("تغییر کد حساب سیستمی مجاز نیست.")
            if orig.is_system and not self.is_active and orig.is_active:
                raise ValidationError("غیرفعال‌سازی حساب سیستمی مجاز نیست.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.is_system:
            raise ValidationError("حذف حساب سیستمی مجاز نیست.")
        if self.journal_lines.exists():
            raise ValidationError("حذف حساب دارای گردش مجاز نیست.")
        return super().delete(*args, **kwargs)


class JournalEntry(models.Model):
    """Double-entry journal header."""

    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "معکوس‌شده"),
    ]

    ROLE_PRIMARY = "primary"
    ROLE_REVERSAL = "reversal"
    ROLE_CLOSING = "closing"
    ROLE_OPENING = "opening"
    ENTRY_ROLE_CHOICES = [
        (ROLE_PRIMARY, "اصلی"),
        (ROLE_REVERSAL, "معکوس"),
        (ROLE_CLOSING, "سند اختتامیه"),
        (ROLE_OPENING, "سند افتتاحیه"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="journal_entries"
    )
    fiscal_year = models.ForeignKey(
        FiscalYear, on_delete=models.PROTECT, related_name="journal_entries"
    )
    number = models.PositiveBigIntegerField("شماره سند", null=True, blank=True)
    effective_date = models.DateField("تاریخ مؤثر", db_index=True)
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)
    posted_at = models.DateTimeField("زمان ثبت قطعی", null=True, blank=True)
    description = models.TextField("شرح سند", blank=True, default="")
    status = models.CharField(
        "وضعیت",
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_DRAFT,
        db_index=True,
    )
    source_type = models.CharField("نوع مبدأ", max_length=64, blank=True, default="")
    source_id = models.BigIntegerField("شناسه مبدأ", null=True, blank=True)
    entry_role = models.CharField(
        "نقش سند", max_length=16, choices=ENTRY_ROLE_CHOICES, default=ROLE_PRIMARY
    )
    rule_code = models.CharField("کد قاعده ثبت", max_length=16, blank=True, default="")
    generation = models.PositiveIntegerField("نسل", default=1)
    posting_rule_version = models.CharField("نسخه قاعده", max_length=16, default="v4.1")
    idempotency_key = models.CharField(
        "کلید یکتایی", max_length=128, null=True, blank=True
    )
    payload_hash = models.CharField("هش محتوا", max_length=64, blank=True, default="")
    reversed_entry = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reversal_entries",
        verbose_name="سند معکوس‌شده",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_journal_entries",
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="posted_journal_entries",
    )

    class Meta:
        verbose_name = "سند حسابداری"
        verbose_name_plural = "اسناد حسابداری"
        ordering = ["effective_date", "number", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "source_type", "source_id", "entry_role", "generation"],
                condition=Q(status="posted", source_id__isnull=False) & ~Q(source_type=""),
                name="uq_je_posted_source",
            ),
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uq_je_idempotency_key",
            ),
            models.UniqueConstraint(
                fields=["business", "fiscal_year", "number"],
                condition=Q(number__isnull=False),
                name="uq_je_business_fy_number",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="draft", number__isnull=True, posted_at__isnull=True)
                    | Q(status__in=["posted", "reversed"], number__isnull=False, posted_at__isnull=False)
                ),
                name="ck_je_status_number_posted_at",
            ),
        ]

    def __str__(self) -> str:
        num = self.number if self.number is not None else "پیش‌نویس"
        return f"سند {num} ({self.effective_date})"


class JournalLine(models.Model):
    """Single debit or credit line of a JournalEntry (exact integer Rials)."""

    journal_entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, related_name="lines"
    )
    line_no = models.PositiveIntegerField("ردیف", default=1)
    account = models.ForeignKey(
        Account, on_delete=models.PROTECT, related_name="journal_lines"
    )
    debit = models.BigIntegerField("بدهکار", default=0)
    credit = models.BigIntegerField("بستانکار", default=0)
    description = models.CharField("شرح ردیف", max_length=255, blank=True, default="")
    dimension_type = models.CharField(
        "نوع تفصیلی", max_length=32, default=Account.DIM_NONE
    )
    dimension_id = models.BigIntegerField("شناسه تفصیلی", null=True, blank=True)
    rule_code = models.CharField("کد قاعده", max_length=16, blank=True, default="")

    class Meta:
        verbose_name = "ردیف سند"
        verbose_name_plural = "ردیف‌های سند"
        ordering = ["line_no", "id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(debit__gt=0, credit=0) | Q(credit__gt=0, debit=0)
                ),
                name="ck_jl_exactly_one_positive_side",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.account.code}: بد {self.debit} / بس {self.credit}"

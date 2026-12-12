"""Reporting app models: staged ImportBatch (Section 15.2)."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import Business


class ImportBatch(models.Model):
    """Staged CSV/XLSX import batch with SHA-256 duplicate prevention."""

    TYPE_PARTIES = "parties"
    TYPE_ITEMS = "items"
    TYPE_OPENING_BALANCE = "opening_balance"
    TYPE_HISTORY = "history"
    IMPORT_TYPE_CHOICES = [
        (TYPE_PARTIES, "اشخاص"),
        (TYPE_ITEMS, "کالاها و خدمات"),
        (TYPE_OPENING_BALANCE, "ماندهٔ اول دوره"),
        (TYPE_HISTORY, "سابقهٔ کامل از برنامهٔ دیگر"),
    ]

    STATUS_STAGED = "staged"
    STATUS_COMMITTED = "committed"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_STAGED, "آماده تأیید (پیش‌نمایش)"),
        (STATUS_COMMITTED, "ثبت نهایی"),
        (STATUS_FAILED, "ناموفق"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="import_batches"
    )
    import_type = models.CharField(
        "نوع ورود داده", max_length=24, choices=IMPORT_TYPE_CHOICES
    )
    file_name = models.CharField("نام فایل", max_length=255)
    file_sha256 = models.CharField("هش SHA-256 فایل", max_length=64, db_index=True)
    column_mapping = models.JSONField("نگاشت ستون‌ها", default=dict, blank=True)
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_STAGED, db_index=True
    )
    preview_summary = models.JSONField("خلاصه پیش‌نمایش", default=dict, blank=True)
    result_report = models.JSONField("گزارش نتیجه", default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="import_batches",
    )
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)
    committed_at = models.DateTimeField("زمان ثبت نهایی", null=True, blank=True)

    class Meta:
        verbose_name = "دسته ورود داده (Import)"
        verbose_name_plural = "دسته‌های ورود داده (Import)"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "file_sha256"],
                condition=Q(status="committed"),
                name="uq_import_batch_committed_sha256",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_import_type_display()} - {self.file_name} ({self.get_status_display()})"


class ModianQueueEntry(models.Model):
    """Phase 14: one posted sales invoice waiting for سامانهٔ مؤدیان.

    Preparation only: nothing is sent anywhere. ``internal_id`` is our own
    unique id, explicitly NOT an official tax id. ``sent`` can only be
    reached through the fake test gateway and is labelled as such.
    """

    STATUS_READY = "ready"
    STATUS_AWAITING_CERTIFICATE = "awaiting_certificate"
    STATUS_SENT = "sent"
    STATUS_REJECTED = "rejected"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_READY, "آمادهٔ ارسال"),
        (STATUS_AWAITING_CERTIFICATE, "در انتظار گواهی"),
        (STATUS_SENT, "ارسال‌شده (آزمایشی)"),
        (STATUS_REJECTED, "ردشده (آزمایشی)"),
        (STATUS_CANCELLED, "ابطال‌شده (فاکتور معکوس شد)"),
    ]

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="modian_queue_entries"
    )
    invoice = models.OneToOneField(
        "commerce.Invoice", on_delete=models.PROTECT, related_name="modian_queue_entry"
    )
    internal_id = models.UUIDField("شناسهٔ یکتای داخلی", unique=True)
    status = models.CharField(
        "وضعیت", max_length=24, choices=STATUS_CHOICES,
        default=STATUS_AWAITING_CERTIFICATE, db_index=True,
    )
    attempts = models.PositiveIntegerField("تعداد تلاش آزمایشی", default=0)
    last_message = models.CharField("آخرین پیام", max_length=255, blank=True, default="")
    gateway_ref = models.CharField(
        "مرجع درگاه آزمایشی", max_length=64, blank=True, default=""
    )
    payload_snapshot = models.JSONField("دادهٔ فاکتور هنگام صف", default=dict, blank=True)
    # Tax period frozen from the invoice's own date (Jalali), so a late
    # submission can never move the invoice into another period.
    tax_period_year = models.PositiveSmallIntegerField("سال دورهٔ مالیاتی", default=0)
    tax_period_month = models.PositiveSmallIntegerField("ماه دورهٔ مالیاتی", default=0)
    # Incomplete-buyer / unknown-label warnings, frozen at queue time and
    # shown explicitly — never silently dropped.
    buyer_warnings = models.JSONField("هشدارهای مشخصات خریدار", default=list, blank=True)
    queued_at = models.DateTimeField("زمان قرارگرفتن در صف", auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    sent_at = models.DateTimeField("زمان ارسال آزمایشی", null=True, blank=True)

    class Meta:
        verbose_name = "ردیف صف سامانهٔ مؤدیان"
        verbose_name_plural = "صف سامانهٔ مؤدیان"
        ordering = ["-queued_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=[
                    "ready", "awaiting_certificate", "sent", "rejected", "cancelled",
                ]),
                name="ck_modian_queue_status_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.internal_id} ({self.get_status_display()})"

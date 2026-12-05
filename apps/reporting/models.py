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

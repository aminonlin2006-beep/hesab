"""AI assistant drafts (phase 19).

A draft is only a proposal: nothing here posts a document. The user
reviews/edits the parsed party and lines and explicitly confirms, which
creates a *draft* sales invoice through the existing commerce path; the
invoice itself still needs the user's own posting step.
"""

from django.conf import settings
from django.db import models


class AiDraft(models.Model):
    STATUS_DRAFT = "draft"
    STATUS_CONFIRMED = "confirmed"
    STATUS_DISCARDED = "discarded"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_CONFIRMED, "تأییدشده"),
        (STATUS_DISCARDED, "کنارگذاشته‌شده"),
    ]

    business = models.ForeignKey(
        "core.Business", on_delete=models.CASCADE, related_name="ai_drafts"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="ai_drafts"
    )
    source_text = models.TextField("متن کاربر")
    # {"party_id": int|None, "party_name": str,
    #  "lines": [{"item_id": int|None, "item_name": str,
    #             "qty_milli": int, "unit_price_rial": int}]}
    parsed = models.JSONField("نتیجهٔ استخراج", default=dict, blank=True)
    provider = models.CharField("ارائه‌دهنده", max_length=32, default="fake")
    status = models.CharField(
        "وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT
    )
    invoice = models.ForeignKey(
        "commerce.Invoice",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_drafts",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-id"]
        verbose_name = "پیش‌نویس دستیار"
        verbose_name_plural = "پیش‌نویس‌های دستیار"

    def __str__(self) -> str:
        return f"پیش‌نویس {self.pk} ({self.get_status_display()})"

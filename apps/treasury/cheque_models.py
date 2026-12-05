"""Batch 5-B models: cheques (received / issued), their status events, and daily cash counts.

Imported at the end of apps.treasury.models so Django registers them in the treasury app.
Every status change of a cheque is one ChequeEvent with its own journal entry (rule codes
P-27 … P-34, see apps.treasury.cheques). A cheque row only keeps the current status; the
history (and every report "as of a date") is read from the events.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q


class Cheque(models.Model):
    KIND_RECEIVED = "received"
    KIND_ISSUED = "issued"
    KIND_CHOICES = [
        (KIND_RECEIVED, "چک دریافتی"),
        (KIND_ISSUED, "چک پرداختی"),
    ]

    ST_IN_HAND = "in_hand"
    ST_CLEARED = "cleared"
    ST_ENDORSED = "endorsed"
    ST_RETURNED = "returned"
    ST_ISSUED = "issued"
    ST_PASSED = "passed"
    ST_BOUNCED = "bounced"
    ST_DELETED = "deleted"
    STATUS_CHOICES = [
        (ST_IN_HAND, "در جریان"),
        (ST_CLEARED, "وصول‌شده"),
        (ST_ENDORSED, "خرج‌شده"),
        (ST_RETURNED, "عودت به صاحب چک"),
        (ST_ISSUED, "صادرشده"),
        (ST_PASSED, "پاس‌شده"),
        (ST_BOUNCED, "برگشتی"),
        (ST_DELETED, "حذف‌شده"),
    ]

    business = models.ForeignKey("core.Business", on_delete=models.PROTECT, related_name="cheques")
    fiscal_year = models.ForeignKey("ledger.FiscalYear", on_delete=models.PROTECT, related_name="cheques")
    kind = models.CharField("نوع چک", max_length=16, choices=KIND_CHOICES, db_index=True)
    number = models.PositiveBigIntegerField("شمارهٔ ثبت", null=True, blank=True)
    serial = models.CharField("شمارهٔ چک", max_length=32)
    sayad_id = models.CharField("شناسهٔ صیاد", max_length=16, blank=True, default="")
    bank_name = models.CharField("بانک صادرکننده", max_length=80, blank=True, default="")
    issue_date = models.DateField("تاریخ ثبت", db_index=True)
    due_date = models.DateField("تاریخ سررسید", db_index=True)
    amount_rial = models.BigIntegerField("مبلغ (ریال)")
    party = models.ForeignKey(
        "commerce.Party", on_delete=models.PROTECT, related_name="cheques", verbose_name="شخص"
    )
    financial_account = models.ForeignKey(
        "treasury.FinancialAccount",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="cheques",
        verbose_name="حساب بانکی",
    )
    endorsee = models.ForeignKey(
        "commerce.Party",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name="خرج‌شده نزد",
    )
    status = models.CharField("وضعیت", max_length=16, choices=STATUS_CHOICES, db_index=True)
    description = models.TextField("شرح", blank=True, default="")
    idempotency_key = models.CharField("کلید یکتایی", max_length=128, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "چک"
        verbose_name_plural = "چک‌ها"
        ordering = ["due_date", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "fiscal_year", "kind", "number"],
                condition=Q(number__isnull=False),
                name="uq_cheque_biz_fy_kind_number",
            ),
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uq_cheque_idempotency_key",
            ),
            models.CheckConstraint(condition=Q(amount_rial__gt=0), name="ck_cheque_amount_pos"),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} {self.serial} ({self.amount_rial})"

    @property
    def is_received(self) -> bool:
        return self.kind == self.KIND_RECEIVED


class ChequeEvent(models.Model):
    EV_RECEIVE = "receive"
    EV_ISSUE = "issue"
    EV_CLEAR = "clear"
    EV_BOUNCE = "bounce"
    EV_RETURN = "return"
    EV_ENDORSE = "endorse"
    EV_ENDORSED_BOUNCE = "endorsed_bounce"
    EVENT_CHOICES = [
        (EV_RECEIVE, "دریافت چک"),
        (EV_ISSUE, "صدور چک"),
        (EV_CLEAR, "وصول یا پاس شدن"),
        (EV_BOUNCE, "برگشت خوردن"),
        (EV_RETURN, "عودت به صاحب چک"),
        (EV_ENDORSE, "خرج چک"),
        (EV_ENDORSED_BOUNCE, "برگشت چک خرج‌شده"),
    ]

    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "حذف‌شده"),
    ]

    business = models.ForeignKey("core.Business", on_delete=models.PROTECT, related_name="cheque_events")
    cheque = models.ForeignKey(Cheque, on_delete=models.PROTECT, related_name="events")
    event_type = models.CharField("رویداد", max_length=24, choices=EVENT_CHOICES)
    effective_date = models.DateField("تاریخ", db_index=True)
    from_status = models.CharField("وضعیت قبلی", max_length=16, blank=True, default="")
    to_status = models.CharField("وضعیت بعدی", max_length=16)
    financial_account = models.ForeignKey(
        "treasury.FinancialAccount", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    ar_party = models.ForeignKey(
        "commerce.Party", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    ar_delta = models.BigIntegerField("اثر بر طلب از شخص", default=0)
    ap_party = models.ForeignKey(
        "commerce.Party", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    ap_delta = models.BigIntegerField("اثر بر بدهی به شخص", default=0)
    status = models.CharField("وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True)
    reversal_date = models.DateField("تاریخ حذف", null=True, blank=True, db_index=True)
    journal_entry = models.ForeignKey(
        "ledger.JournalEntry", null=True, blank=True, on_delete=models.PROTECT, related_name="+",
        verbose_name="سند حسابداری",
    )
    description = models.CharField("شرح", max_length=255, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "رویداد چک"
        verbose_name_plural = "رویدادهای چک"
        ordering = ["effective_date", "id"]

    def __str__(self) -> str:
        return f"{self.get_event_type_display()} — {self.cheque_id}"


class CashCount(models.Model):
    """«تسویهٔ روزانهٔ صندوق»: counted cash vs. the book balance at the end of a day."""

    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "حذف‌شده"),
    ]

    business = models.ForeignKey("core.Business", on_delete=models.PROTECT, related_name="cash_counts")
    fiscal_year = models.ForeignKey("ledger.FiscalYear", on_delete=models.PROTECT, related_name="cash_counts")
    financial_account = models.ForeignKey(
        "treasury.FinancialAccount", on_delete=models.PROTECT, related_name="cash_counts", verbose_name="صندوق"
    )
    count_date = models.DateField("تاریخ شمارش", db_index=True)
    system_balance_rial = models.BigIntegerField("ماندهٔ دفتر (ریال)")
    counted_rial = models.BigIntegerField("شمارش واقعی (ریال)")
    difference_rial = models.BigIntegerField("اختلاف (ریال)")
    cash_tx = models.ForeignKey(
        "treasury.CashTransaction", null=True, blank=True, on_delete=models.PROTECT, related_name="+",
        verbose_name="سند کسری یا اضافه",
    )
    status = models.CharField("وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_POSTED, db_index=True)
    note = models.CharField("یادداشت", max_length=255, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "شمارش صندوق"
        verbose_name_plural = "شمارش‌های صندوق"
        ordering = ["-count_date", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(counted_rial__gte=0), name="ck_cashcount_counted_nonneg"),
        ]

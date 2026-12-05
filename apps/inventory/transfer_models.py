"""Batch 5-C3: «برگهٔ انتقال بین انبارها». Imported at the end of apps.inventory.models.

A transfer moves stock at its moving-average cost from one warehouse to another. The item's
total value does not change, so it has no journal entry: the warehouse-out movements
(source_type "stock_transfer_out") and warehouse-in movements ("stock_transfer_in") cancel out.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q


class StockTransfer(models.Model):
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_POSTED, "قطعی"),
        (STATUS_REVERSED, "حذف‌شده"),
    ]

    business = models.ForeignKey("core.Business", on_delete=models.PROTECT, related_name="stock_transfers")
    fiscal_year = models.ForeignKey("ledger.FiscalYear", on_delete=models.PROTECT, related_name="stock_transfers")
    number = models.PositiveBigIntegerField("شماره", null=True, blank=True)
    effective_date = models.DateField("تاریخ", db_index=True)
    from_warehouse = models.ForeignKey(
        "inventory.Warehouse", on_delete=models.PROTECT, related_name="transfers_out", verbose_name="از انبار"
    )
    to_warehouse = models.ForeignKey(
        "inventory.Warehouse", on_delete=models.PROTECT, related_name="transfers_in", verbose_name="به انبار"
    )
    status = models.CharField("وضعیت", max_length=16, choices=STATUS_CHOICES, default=STATUS_POSTED, db_index=True)
    reversal_date = models.DateField("تاریخ حذف", null=True, blank=True)
    description = models.CharField("شرح", max_length=255, blank=True, default="")
    idempotency_key = models.CharField("کلید یکتایی", max_length=128, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "انتقال بین انبارها"
        verbose_name_plural = "انتقال‌های بین انبارها"
        ordering = ["-effective_date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "fiscal_year", "number"],
                condition=Q(number__isnull=False),
                name="uq_stock_transfer_number",
            ),
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uq_stock_transfer_idempotency",
            ),
        ]


class StockTransferLine(models.Model):
    transfer = models.ForeignKey(StockTransfer, on_delete=models.PROTECT, related_name="lines")
    line_no = models.PositiveIntegerField("ردیف")
    item = models.ForeignKey("inventory.Item", on_delete=models.PROTECT, related_name="+", verbose_name="کالا")
    qty_milli = models.BigIntegerField("تعداد (هزارم واحد)")
    value_rial = models.BigIntegerField("ارزش منتقل‌شده (ریال)", default=0)

    class Meta:
        verbose_name = "ردیف انتقال"
        verbose_name_plural = "ردیف‌های انتقال"
        ordering = ["line_no"]
        constraints = [
            models.UniqueConstraint(fields=["transfer", "line_no"], name="uq_stock_transfer_line_no"),
            models.CheckConstraint(condition=Q(qty_milli__gt=0), name="ck_stock_transfer_line_qty_pos"),
        ]

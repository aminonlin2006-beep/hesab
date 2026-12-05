import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0010_membership_limits"),
        ("ledger", "0005_phase5a_remaining_labels"),
        ("inventory", "0007_item_reorder_point"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="StockTransfer",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("number", models.PositiveBigIntegerField(blank=True, null=True, verbose_name="شماره")),
                ("effective_date", models.DateField(db_index=True, verbose_name="تاریخ")),
                ("status", models.CharField(choices=[("posted", "قطعی"), ("reversed", "حذف‌شده")], db_index=True, default="posted", max_length=16, verbose_name="وضعیت")),
                ("reversal_date", models.DateField(blank=True, null=True, verbose_name="تاریخ حذف")),
                ("description", models.CharField(blank=True, default="", max_length=255, verbose_name="شرح")),
                ("idempotency_key", models.CharField(blank=True, max_length=128, null=True, verbose_name="کلید یکتایی")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="stock_transfers", to="core.business")),
                ("created_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("fiscal_year", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="stock_transfers", to="ledger.fiscalyear")),
                ("from_warehouse", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="transfers_out", to="inventory.warehouse", verbose_name="از انبار")),
                ("to_warehouse", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="transfers_in", to="inventory.warehouse", verbose_name="به انبار")),
            ],
            options={
                "verbose_name": "انتقال بین انبارها",
                "verbose_name_plural": "انتقال‌های بین انبارها",
                "ordering": ["-effective_date", "-id"],
            },
        ),
        migrations.AddConstraint(
            model_name="stocktransfer",
            constraint=models.UniqueConstraint(condition=models.Q(("number__isnull", False)), fields=("business", "fiscal_year", "number"), name="uq_stock_transfer_number"),
        ),
        migrations.AddConstraint(
            model_name="stocktransfer",
            constraint=models.UniqueConstraint(condition=models.Q(("idempotency_key__isnull", False)), fields=("business", "idempotency_key"), name="uq_stock_transfer_idempotency"),
        ),
        migrations.CreateModel(
            name="StockTransferLine",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("line_no", models.PositiveIntegerField(verbose_name="ردیف")),
                ("qty_milli", models.BigIntegerField(verbose_name="تعداد (هزارم واحد)")),
                ("value_rial", models.BigIntegerField(default=0, verbose_name="ارزش منتقل‌شده (ریال)")),
                ("item", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to="inventory.item", verbose_name="کالا")),
                ("transfer", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="lines", to="inventory.stocktransfer")),
            ],
            options={
                "verbose_name": "ردیف انتقال",
                "verbose_name_plural": "ردیف‌های انتقال",
                "ordering": ["line_no"],
            },
        ),
        migrations.AddConstraint(
            model_name="stocktransferline",
            constraint=models.UniqueConstraint(fields=("transfer", "line_no"), name="uq_stock_transfer_line_no"),
        ),
        migrations.AddConstraint(
            model_name="stocktransferline",
            constraint=models.CheckConstraint(condition=models.Q(("qty_milli__gt", 0)), name="ck_stock_transfer_line_qty_pos"),
        ),
    ]

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("commerce", "0010_invoice_shipping_replaces"),
        ("core", "0011_business_logo"),
        ("ledger", "0005_phase5a_remaining_labels"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PublicLink",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "kind",
                    models.CharField(
                        choices=[("invoice", "فاکتور"), ("party_statement", "صورت‌حساب شخص")],
                        db_index=True,
                        max_length=24,
                        verbose_name="نوع سند",
                    ),
                ),
                ("date_from", models.DateField(blank=True, null=True, verbose_name="از تاریخ")),
                ("date_to", models.DateField(blank=True, null=True, verbose_name="تا تاریخ")),
                ("detail", models.BooleanField(default=False, verbose_name="با ریز اقلام")),
                ("token", models.CharField(db_index=True, max_length=64, unique=True, verbose_name="توکن")),
                ("is_active", models.BooleanField(db_index=True, default=True, verbose_name="فعال")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("revoked_at", models.DateTimeField(blank=True, null=True, verbose_name="زمان ابطال")),
                (
                    "business",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="public_links",
                        to="core.business",
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "fiscal_year",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="ledger.fiscalyear",
                    ),
                ),
                (
                    "invoice",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="public_links",
                        to="commerce.invoice",
                    ),
                ),
                (
                    "party",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="public_links",
                        to="commerce.party",
                    ),
                ),
            ],
            options={
                "verbose_name": "لینک عمومی",
                "verbose_name_plural": "لینک‌های عمومی",
                "ordering": ["-created_at", "-id"],
            },
        ),
    ]

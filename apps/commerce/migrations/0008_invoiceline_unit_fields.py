"""Fix-25: quantity and price in the unit chosen on the invoice line.

No backfill: rows of posted invoices are immutable (DB trigger hesabb_guard_invoiceline).
On existing rows the new columns stay 0, which InvoiceLine.uses_alt_unit reads as
"entered in the base unit", so qty_milli / unit_price_rial remain the values shown.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("commerce", "0007_phase5a_ui_labels"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoiceline",
            name="qty_in_unit_milli",
            field=models.BigIntegerField(default=0, verbose_name="تعداد به واحد ردیف (هزارم)"),
        ),
        migrations.AddField(
            model_name="invoiceline",
            name="unit_price_in_unit_rial",
            field=models.BigIntegerField(default=0, verbose_name="قیمت هر واحد ردیف (ریال)"),
        ),
    ]

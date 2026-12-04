"""Section 12-B: optional shipping details on invoices and the link from a corrected invoice to the one it replaces.

Both are set while the row is still a draft (inside post_invoice), so the immutability triggers on posted
invoices are not touched; existing rows get an empty dict / NULL.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("commerce", "0009_party_without_role"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="shipping",
            field=models.JSONField(blank=True, default=dict, verbose_name="اطلاعات حمل بار"),
        ),
        migrations.AddField(
            model_name="invoice",
            name="replaces",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="replaced_by",
                to="commerce.invoice",
                verbose_name="جایگزینِ فاکتور",
            ),
        ),
    ]

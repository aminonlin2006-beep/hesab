"""Section 12-3: a person needs no customer/vendor role (flags are filled by documents)."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("commerce", "0008_invoiceline_unit_fields"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="party",
            name="ck_party_at_least_one_role",
        ),
    ]

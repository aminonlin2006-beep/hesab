"""Review 2026-12-13: work in progress moves from 1109 to 1110.

1109 is «اسناد دریافتنی» (received cheques, person detail) in the cheque
module; production had reused the same code for «کالای در جریان ساخت», so
whichever module came first broke the other and the 1109 balance meant two
things. A business whose 1109 was created by production (no person detail,
production's name) gets that account renumbered to 1110; its journal lines
follow by foreign key, so history is unchanged. Cheque-made 1109 accounts
are left alone.
"""

from django.db import migrations

WIP_NAME = "کالای در جریان ساخت"


def forwards(apps, schema_editor):
    Account = apps.get_model("ledger", "Account")
    for acc in Account.objects.filter(code="1109", name=WIP_NAME).exclude(control_dimension_type="party"):
        if Account.objects.filter(business_id=acc.business_id, code="1110").exists():
            raise RuntimeError(
                f"business {acc.business_id}: 1110 already exists; move work in progress by hand"
            )
        acc.code = "1110"
        acc.save(update_fields=["code"])


def backwards(apps, schema_editor):
    Account = apps.get_model("ledger", "Account")
    for acc in Account.objects.filter(code="1110", name=WIP_NAME):
        if not Account.objects.filter(business_id=acc.business_id, code="1109").exists():
            acc.code = "1109"
            acc.save(update_fields=["code"])


class Migration(migrations.Migration):
    dependencies = [
        ("production", "0002_ordermaterialinput_orderstationprogress_and_more"),
        ("ledger", "0006_activate_vat_accounts"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]

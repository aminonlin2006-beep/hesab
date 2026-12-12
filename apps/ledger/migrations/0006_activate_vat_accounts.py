"""Phase 11: activate the VAT accounts 1108/2104 for existing businesses."""

from django.db import migrations


def activate(apps, schema_editor):
    Account = apps.get_model("ledger", "Account")
    Account.objects.filter(code="1108").update(
        is_active=True, name="اعتبار مالیات بر ارزش افزودهٔ خرید"
    )
    Account.objects.filter(code="2104").update(
        is_active=True, name="مالیات بر ارزش افزودهٔ فروش"
    )


def deactivate(apps, schema_editor):
    Account = apps.get_model("ledger", "Account")
    Account.objects.filter(code__in=["1108", "2104"]).update(is_active=False)


class Migration(migrations.Migration):
    dependencies = [("ledger", "0005_phase5a_remaining_labels")]
    operations = [migrations.RunPython(activate, deactivate)]

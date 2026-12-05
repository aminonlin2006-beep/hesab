from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0009_reminder"),
    ]

    operations = [
        migrations.AddField(
            model_name="businessmembership",
            name="allowed_financial_account_ids",
            field=models.JSONField(blank=True, default=list, verbose_name="صندوق و بانک‌های مجاز"),
        ),
        migrations.AddField(
            model_name="businessmembership",
            name="allowed_warehouse_ids",
            field=models.JSONField(blank=True, default=list, verbose_name="انبارهای مجاز"),
        ),
        migrations.AddField(
            model_name="businessmembership",
            name="can_change_sale_price",
            field=models.BooleanField(default=True, verbose_name="اجازهٔ تغییر قیمت فروش"),
        ),
    ]

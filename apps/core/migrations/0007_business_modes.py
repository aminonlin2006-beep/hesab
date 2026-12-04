from django.db import migrations, models


def turn_on_for_existing(apps, schema_editor):
    Business = apps.get_model("core", "Business")
    Business.objects.update(simple_mode=True, auto_settle=True)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0006_phase5a_remaining_labels"),
    ]

    operations = [
        migrations.AddField(
            model_name="business",
            name="simple_mode",
            field=models.BooleanField(default=False, verbose_name="حالت ساده (منوی حسابداری و گزینه‌های فنی پنهان)"),
        ),
        migrations.AddField(
            model_name="business",
            name="auto_settle",
            field=models.BooleanField(default=False, verbose_name="تسویهٔ خودکار دریافت و پرداخت با قدیمی‌ترین فاکتور"),
        ),
        migrations.AddField(
            model_name="business",
            name="modules",
            field=models.JSONField(blank=True, default=dict, verbose_name="ماژول‌ها (روشن/خاموش و محل منو)"),
        ),
        migrations.RunPython(turn_on_for_existing, migrations.RunPython.noop),
    ]

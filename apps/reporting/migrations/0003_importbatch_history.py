from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("reporting", "0002_phase5a_remaining_labels"),
    ]

    operations = [
        migrations.AlterField(
            model_name="importbatch",
            name="import_type",
            field=models.CharField(
                choices=[
                    ("parties", "اشخاص"),
                    ("items", "کالاها و خدمات"),
                    ("opening_balance", "ماندهٔ اول دوره"),
                    ("history", "سابقهٔ کامل از برنامهٔ دیگر"),
                ],
                max_length=24,
                verbose_name="نوع ورود داده",
            ),
        ),
    ]

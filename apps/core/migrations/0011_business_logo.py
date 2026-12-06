from django.db import migrations, models

import apps.core.models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0010_membership_limits"),
    ]

    operations = [
        migrations.AddField(
            model_name="business",
            name="logo",
            field=models.FileField(
                blank=True,
                default="",
                max_length=255,
                upload_to=apps.core.models._business_logo_path,
                verbose_name="لوگوی کسب‌وکار",
            ),
        ),
    ]

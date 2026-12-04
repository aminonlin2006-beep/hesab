import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import apps.core.models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0007_business_modes"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Attachment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("doc_type", models.CharField(db_index=True, max_length=32, verbose_name="نوع سند")),
                ("doc_id", models.PositiveBigIntegerField(db_index=True, verbose_name="شناسهٔ سند")),
                ("file", models.FileField(max_length=255, upload_to=apps.core.models._attachment_path, verbose_name="فایل")),
                ("original_name", models.CharField(blank=True, default="", max_length=200, verbose_name="نام فایل")),
                ("content_type", models.CharField(blank=True, default="", max_length=100, verbose_name="نوع فایل")),
                ("size", models.PositiveIntegerField(default=0, verbose_name="اندازه (بایت)")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="attachments", to="core.business")),
                ("uploaded_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"verbose_name": "پیوست", "verbose_name_plural": "پیوست‌ها", "ordering": ["id"]},
        ),
    ]

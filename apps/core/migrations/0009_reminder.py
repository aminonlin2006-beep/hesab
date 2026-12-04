import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0008_attachment"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Reminder",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("doc_type", models.CharField(db_index=True, max_length=32, verbose_name="نوع سند")),
                ("doc_id", models.PositiveBigIntegerField(db_index=True, verbose_name="شناسهٔ سند")),
                ("due_date", models.DateField(db_index=True, verbose_name="تاریخ موعد")),
                ("days_before", models.PositiveSmallIntegerField(default=2, verbose_name="چند روز قبل یادآوری شود")),
                ("note", models.CharField(blank=True, default="", max_length=200, verbose_name="یادداشت")),
                ("is_active", models.BooleanField(default=True, verbose_name="روشن")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="reminders", to="core.business")),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"verbose_name": "یادآوری", "verbose_name_plural": "یادآوری‌ها", "ordering": ["due_date", "id"]},
        ),
        migrations.AddConstraint(
            model_name="reminder",
            constraint=models.UniqueConstraint(fields=("business", "doc_type", "doc_id"), name="uq_reminder_doc"),
        ),
    ]

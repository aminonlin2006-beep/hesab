from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0006_phase5a_remaining_labels"),
    ]

    operations = [
        migrations.AddField(
            model_name="item",
            name="reorder_point_milli",
            field=models.BigIntegerField(default=0, verbose_name="نقطهٔ سفارش (هزارم واحد)"),
        ),
    ]

import apps.assistant.models
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('assistant', '0001_initial'),
        ('treasury', '0008_alter_cashtransaction_tx_type'),
    ]

    operations = [
        migrations.AddField(
            model_name='aidraft',
            name='kind',
            field=models.CharField(choices=[('sales', 'پیش‌فاکتور فروش'), ('purchase', 'پیش‌فاکتور خرید'), ('expense', 'پیش‌نویس هزینه')], default='sales', max_length=16, verbose_name='نوع پیش‌نویس'),
        ),
        migrations.AddField(
            model_name='aidraft',
            name='image',
            field=models.FileField(blank=True, default='', max_length=255, upload_to=apps.assistant.models._draft_image_path, verbose_name='تصویر فاکتور'),
        ),
        migrations.AddField(
            model_name='aidraft',
            name='cash_transaction',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='ai_drafts', to='treasury.cashtransaction'),
        ),
        migrations.AlterField(
            model_name='aidraft',
            name='source_text',
            field=models.TextField(blank=True, default='', verbose_name='متن کاربر'),
        ),
    ]

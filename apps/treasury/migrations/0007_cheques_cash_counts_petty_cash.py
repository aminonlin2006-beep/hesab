"""Batch 5-B: cheques + events, daily cash counts, petty-cash flag, cheque settlement sources."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

FORWARD_SQL = r"""
DROP TRIGGER IF EXISTS hesabb_chequeevent_immutable ON treasury_chequeevent;
CREATE TRIGGER hesabb_chequeevent_immutable BEFORE UPDATE OR DELETE ON treasury_chequeevent
FOR EACH ROW EXECUTE FUNCTION hesabb_guard_status_doc();
"""

REVERSE_SQL = r"""
DROP TRIGGER IF EXISTS hesabb_chequeevent_immutable ON treasury_chequeevent;
"""


def _apply_forward(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cur:
            cur.execute(FORWARD_SQL)


def _apply_reverse(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cur:
            cur.execute(REVERSE_SQL)


class Migration(migrations.Migration):
    dependencies = [
        ("commerce", "0010_invoice_shipping_replaces"),
        ("core", "0010_membership_limits"),
        ("ledger", "0005_phase5a_remaining_labels"),
        ("treasury", "0006_phase5a_ui_labels"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="financialaccount",
            name="is_petty_cash",
            field=models.BooleanField(default=False, verbose_name="تنخواه‌گردان"),
        ),
        migrations.AddField(
            model_name="financialaccount",
            name="holder_name",
            field=models.CharField(blank=True, default="", max_length=150, verbose_name="تنخواه‌دار"),
        ),
        migrations.AlterField(
            model_name="allocation",
            name="source_type",
            field=models.CharField(
                choices=[
                    ("cash_tx", "دریافت / پرداخت"),
                    ("return_credit", "اعتبار برگشت"),
                    ("opening_balance_credit", "مانده اول دوره بستانکار/بدهکار"),
                    ("party_adjustment", "اصلاح حساب اشخاص"),
                    ("cheque_in", "چک دریافتی"),
                    ("cheque_out", "چک پرداختی یا خرج‌شده"),
                ],
                max_length=32,
                verbose_name="نوع مبدأ",
            ),
        ),
        migrations.CreateModel(
            name="Cheque",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(choices=[("received", "چک دریافتی"), ("issued", "چک پرداختی")], db_index=True, max_length=16, verbose_name="نوع چک")),
                ("number", models.PositiveBigIntegerField(blank=True, null=True, verbose_name="شمارهٔ ثبت")),
                ("serial", models.CharField(max_length=32, verbose_name="شمارهٔ چک")),
                ("sayad_id", models.CharField(blank=True, default="", max_length=16, verbose_name="شناسهٔ صیاد")),
                ("bank_name", models.CharField(blank=True, default="", max_length=80, verbose_name="بانک صادرکننده")),
                ("issue_date", models.DateField(db_index=True, verbose_name="تاریخ ثبت")),
                ("due_date", models.DateField(db_index=True, verbose_name="تاریخ سررسید")),
                ("amount_rial", models.BigIntegerField(verbose_name="مبلغ (ریال)")),
                ("status", models.CharField(choices=[("in_hand", "در جریان"), ("cleared", "وصول‌شده"), ("endorsed", "خرج‌شده"), ("returned", "عودت به صاحب چک"), ("issued", "صادرشده"), ("passed", "پاس‌شده"), ("bounced", "برگشتی"), ("deleted", "حذف‌شده")], db_index=True, max_length=16, verbose_name="وضعیت")),
                ("description", models.TextField(blank=True, default="", verbose_name="شرح")),
                ("idempotency_key", models.CharField(blank=True, max_length=128, null=True, verbose_name="کلید یکتایی")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cheques", to="core.business")),
                ("created_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("endorsee", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="commerce.party", verbose_name="خرج‌شده نزد")),
                ("financial_account", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="cheques", to="treasury.financialaccount", verbose_name="حساب بانکی")),
                ("fiscal_year", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cheques", to="ledger.fiscalyear")),
                ("party", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cheques", to="commerce.party", verbose_name="شخص")),
            ],
            options={
                "verbose_name": "چک",
                "verbose_name_plural": "چک‌ها",
                "ordering": ["due_date", "id"],
            },
        ),
        migrations.AddConstraint(
            model_name="cheque",
            constraint=models.UniqueConstraint(condition=models.Q(("number__isnull", False)), fields=("business", "fiscal_year", "kind", "number"), name="uq_cheque_biz_fy_kind_number"),
        ),
        migrations.AddConstraint(
            model_name="cheque",
            constraint=models.UniqueConstraint(condition=models.Q(("idempotency_key__isnull", False)), fields=("business", "idempotency_key"), name="uq_cheque_idempotency_key"),
        ),
        migrations.AddConstraint(
            model_name="cheque",
            constraint=models.CheckConstraint(condition=models.Q(("amount_rial__gt", 0)), name="ck_cheque_amount_pos"),
        ),
        migrations.CreateModel(
            name="ChequeEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event_type", models.CharField(choices=[("receive", "دریافت چک"), ("issue", "صدور چک"), ("clear", "وصول یا پاس شدن"), ("bounce", "برگشت خوردن"), ("return", "عودت به صاحب چک"), ("endorse", "خرج چک"), ("endorsed_bounce", "برگشت چک خرج‌شده")], max_length=24, verbose_name="رویداد")),
                ("effective_date", models.DateField(db_index=True, verbose_name="تاریخ")),
                ("from_status", models.CharField(blank=True, default="", max_length=16, verbose_name="وضعیت قبلی")),
                ("to_status", models.CharField(max_length=16, verbose_name="وضعیت بعدی")),
                ("ar_delta", models.BigIntegerField(default=0, verbose_name="اثر بر طلب از شخص")),
                ("ap_delta", models.BigIntegerField(default=0, verbose_name="اثر بر بدهی به شخص")),
                ("status", models.CharField(choices=[("draft", "پیش‌نویس"), ("posted", "قطعی"), ("reversed", "حذف‌شده")], db_index=True, default="draft", max_length=16, verbose_name="وضعیت")),
                ("reversal_date", models.DateField(blank=True, db_index=True, null=True, verbose_name="تاریخ حذف")),
                ("description", models.CharField(blank=True, default="", max_length=255, verbose_name="شرح")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("ap_party", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="commerce.party")),
                ("ar_party", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="commerce.party")),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cheque_events", to="core.business")),
                ("cheque", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="events", to="treasury.cheque")),
                ("created_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("financial_account", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="treasury.financialaccount")),
                ("journal_entry", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="ledger.journalentry", verbose_name="سند حسابداری")),
            ],
            options={
                "verbose_name": "رویداد چک",
                "verbose_name_plural": "رویدادهای چک",
                "ordering": ["effective_date", "id"],
            },
        ),
        migrations.CreateModel(
            name="CashCount",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("count_date", models.DateField(db_index=True, verbose_name="تاریخ شمارش")),
                ("system_balance_rial", models.BigIntegerField(verbose_name="ماندهٔ دفتر (ریال)")),
                ("counted_rial", models.BigIntegerField(verbose_name="شمارش واقعی (ریال)")),
                ("difference_rial", models.BigIntegerField(verbose_name="اختلاف (ریال)")),
                ("status", models.CharField(choices=[("posted", "قطعی"), ("reversed", "حذف‌شده")], db_index=True, default="posted", max_length=16, verbose_name="وضعیت")),
                ("note", models.CharField(blank=True, default="", max_length=255, verbose_name="یادداشت")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cash_counts", to="core.business")),
                ("cash_tx", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="treasury.cashtransaction", verbose_name="سند کسری یا اضافه")),
                ("created_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("financial_account", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cash_counts", to="treasury.financialaccount", verbose_name="صندوق")),
                ("fiscal_year", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cash_counts", to="ledger.fiscalyear")),
            ],
            options={
                "verbose_name": "شمارش صندوق",
                "verbose_name_plural": "شمارش‌های صندوق",
                "ordering": ["-count_date", "-id"],
            },
        ),
        migrations.AddConstraint(
            model_name="cashcount",
            constraint=models.CheckConstraint(condition=models.Q(("counted_rial__gte", 0)), name="ck_cashcount_counted_nonneg"),
        ),
        migrations.RunPython(_apply_forward, _apply_reverse),
    ]

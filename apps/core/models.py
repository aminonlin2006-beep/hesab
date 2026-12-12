"""Core models: User, Business, Role, BusinessMembership, SettingChange, AuditEvent, DocumentCounter."""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import connection, models
from django.db.models import Q
from django.db.models.functions import Length, Trim
from django.db.models.lookups import GreaterThan

from apps.core.permissions import (
    ROLE_ACCOUNTANT,
    ROLE_DEFAULT_PERMISSIONS,
    ROLE_MANAGER,
    ROLE_OPERATOR,
    ROLE_VIEWER,
)

SENSITIVE_AUDIT_KEY_FRAGMENTS = (
    "password",
    "secret",
    "token",
    "private_key",
    "api_key",
    "authorization",
    "cookie",
    "sessionid",
)


def sanitize_audit_details(data: object) -> object:
    """Recursively redact sensitive keys before persisting AuditEvent.details."""
    if isinstance(data, dict):
        cleaned: dict[str, object] = {}
        for k, v in data.items():
            key_str = str(k)
            lowered = key_str.lower()
            if any(frag in lowered for frag in SENSITIVE_AUDIT_KEY_FRAGMENTS):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = sanitize_audit_details(v)
        return cleaned
    if isinstance(data, list):
        return [sanitize_audit_details(item) for item in data]
    return data


class User(AbstractUser):
    """Custom user model configured before initial migrations."""

    display_name = models.CharField("نام نمایشی", max_length=150, blank=True)

    class Meta:
        verbose_name = "کاربر"
        verbose_name_plural = "کاربران"

    def __str__(self) -> str:
        return self.display_name or self.username


def _business_logo_path(instance, filename: str) -> str:
    import uuid as _uuid
    from pathlib import Path as _Path

    ext = _Path(filename).suffix.lower()[:8]
    return f"logos/{instance.pk or 'new'}/{_uuid.uuid4().hex}{ext}"


class Business(models.Model):
    """Business entity and Section 16 configuration."""

    DISPLAY_RIAL = "rial"
    DISPLAY_TOMAN = "toman"
    DISPLAY_CURRENCY_CHOICES = [
        (DISPLAY_TOMAN, "تومان"),
        (DISPLAY_RIAL, "ریال"),
    ]

    NEG_INV_BLOCK = "block"
    NEG_INV_ALLOW = "allow"
    NEGATIVE_INVENTORY_CHOICES = [
        (NEG_INV_BLOCK, "اجازه نده"),
        (NEG_INV_ALLOW, "اجازه بده"),
    ]

    POS_BANK = "1102"
    POS_IN_TRANSIT = "1103"
    POS_SETTLEMENT_CHOICES = [
        (POS_BANK, "بانک (1102)"),
        (POS_IN_TRANSIT, "وجوه در راه (1103)"),
    ]

    name = models.CharField("نام کسب‌وکار", max_length=150)
    code = models.SlugField("شناسه یکتا", max_length=64, unique=True)
    is_active = models.BooleanField("فعال", default=True)

    # Section 16 settings
    display_currency = models.CharField(
        "واحد نمایش پول",
        max_length=10,
        choices=DISPLAY_CURRENCY_CHOICES,
        default=DISPLAY_TOMAN,
    )
    fiscal_year_start_month = models.PositiveSmallIntegerField(
        "ماه شروع سال مالی", default=1
    )
    fiscal_year_start_day = models.PositiveSmallIntegerField(
        "روز شروع سال مالی", default=1
    )
    lock_date = models.DateField("تاریخ قفل اسناد", null=True, blank=True)
    negative_inventory_policy = models.CharField(
        "سیاست موجودی منفی کالا",
        max_length=16,
        choices=NEGATIVE_INVENTORY_CHOICES,
        default=NEG_INV_BLOCK,
    )
    default_opening_account_code = models.CharField(
        "حساب مقابل اطلاعات اول دوره", max_length=16, default="3101"
    )
    default_closing_equity_account_code = models.CharField(
        "حساب مقصد سود و زیان", max_length=16, default="3103"
    )
    pos_settlement_account_code = models.CharField(
        "مقصد کارت‌خوان",
        max_length=16,
        choices=POS_SETTLEMENT_CHOICES,
        default=POS_BANK,
    )
    doc_number_prefixes = models.JSONField(
        "پیشوند شماره‌گذاری اسناد", default=dict, blank=True
    )
    operator_discount_cap_pct = models.PositiveSmallIntegerField(
        "سقف تخفیف اپراتور (درصد)", default=10, null=True, blank=True
    )
    # Batch 3: plain-looking app with the accounting machinery behind the scenes.
    # Model defaults stay off (old tests/businesses created in code); migration 0007 and the
    # settings page turn them on for real businesses.
    simple_mode = models.BooleanField(
        "حالت ساده (منوی حسابداری و گزینه‌های فنی پنهان)", default=False
    )
    # Phase 11: VAT master switch. Off (default) = no VAT calculation or
    # tax journal lines on new invoices; past invoices keep their snapshot.
    vat_enabled = models.BooleanField(
        "مالیات بر ارزش افزوده روشن است", default=False
    )
    # Phase 14: سامانهٔ مؤدیان preparation only. Off (default) = no queue.
    # On = posted sales invoices are queued for a later submission; selling
    # is never blocked, with or without a certificate. Real submission is
    # not built: it needs a certificate, the official format and a verified
    # sample (docs/modian-prep-decision.md).
    modian_enabled = models.BooleanField(
        "آماده‌سازی سامانهٔ مؤدیان روشن است", default=False
    )
    # Declaration only: the user says they hold a certificate. No certificate
    # file/key is stored and nothing is sent anywhere in this phase.
    modian_certificate_declared = models.BooleanField(
        "گواهی سامانهٔ مؤدیان دارم (فقط اعلام)", default=False
    )
    # Phase 16: payroll/production master switches, same pattern as VAT and
    # modian but default ON so current behaviour does not change. Off hides
    # the section from the menu and closes its pages with a clear message;
    # past data, documents and financial reports stay untouched.
    payroll_enabled = models.BooleanField(
        "حقوق و دستمزد روشن است", default=True
    )
    production_enabled = models.BooleanField(
        "تولید و بهای تمام‌شده روشن است", default=True
    )
    # Phase 17: work management master switch, default OFF (new module).
    # Off hides the section and closes its pages; plans and confirmed
    # attendance already linked to payroll stay untouched.
    work_management_enabled = models.BooleanField(
        "مدیریت کار و کارگر روشن است", default=False
    )
    # Phase 19: AI assistant master switch, default OFF. Drafts only;
    # posting is always the user's own step (docs/ai-assistant-decision.md).
    ai_assistant_enabled = models.BooleanField(
        "دستیار هوشمند روشن است", default=False
    )
    auto_settle = models.BooleanField(
        "تسویهٔ خودکار دریافت و پرداخت با قدیمی‌ترین فاکتور", default=False
    )
    modules = models.JSONField(
        "ماژول‌ها (روشن/خاموش و محل منو)", default=dict, blank=True
    )
    logo = models.FileField(
        "لوگوی کسب‌وکار", upload_to=_business_logo_path, blank=True, default="", max_length=255
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "کسب‌وکار"
        verbose_name_plural = "کسب‌وکارها"
        constraints = [
            models.CheckConstraint(
                condition=Q(fiscal_year_start_month__gte=1, fiscal_year_start_month__lte=12),
                name="ck_business_fy_month_range",
            ),
            models.CheckConstraint(
                condition=Q(fiscal_year_start_day__gte=1, fiscal_year_start_day__lte=31),
                name="ck_business_fy_day_range",
            ),
            models.CheckConstraint(
                condition=(
                    Q(operator_discount_cap_pct__isnull=True)
                    | Q(operator_discount_cap_pct__gte=0, operator_discount_cap_pct__lte=100)
                ),
                name="ck_business_operator_discount_cap",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class Role(models.Model):
    """Role definition with server-side permission list (Section 4.1)."""

    CODE_CHOICES = [
        (ROLE_MANAGER, "مدیر"),
        (ROLE_ACCOUNTANT, "حسابدار"),
        (ROLE_OPERATOR, "اپراتور"),
        (ROLE_VIEWER, "فقط‌مشاهده"),
    ]

    code = models.CharField("کد نقش", max_length=32, choices=CODE_CHOICES, unique=True)
    title = models.CharField("عنوان فارسی", max_length=64)
    permissions = models.JSONField("مجوزها", default=list, blank=True)

    class Meta:
        verbose_name = "نقش"
        verbose_name_plural = "نقش‌ها"

    def __str__(self) -> str:
        return self.title

    @classmethod
    def ensure_defaults(cls) -> dict[str, "Role"]:
        """Idempotently ensure the 4 standard Section 4.1 roles exist."""
        titles = dict(cls.CODE_CHOICES)
        roles: dict[str, Role] = {}
        for code, perms in ROLE_DEFAULT_PERMISSIONS.items():
            role, _ = cls.objects.get_or_create(
                code=code,
                defaults={"title": titles[code], "permissions": list(perms)},
            )
            roles[code] = role
        return roles


class BusinessMembership(models.Model):
    """Links a user to a business with a role and optional per-member overrides."""

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="memberships"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="memberships"
    )
    role = models.ForeignKey(
        Role, on_delete=models.PROTECT, related_name="memberships"
    )
    extra_permissions = models.JSONField("مجوزهای افزوده", default=list, blank=True)
    revoked_permissions = models.JSONField("مجوزهای سلب‌شده", default=list, blank=True)
    # Batch 5-B: per-member limits (empty list = all). Ids of treasury.FinancialAccount /
    # inventory.Warehouse; kept as ids because core must not point to later apps.
    allowed_financial_account_ids = models.JSONField("صندوق و بانک‌های مجاز", default=list, blank=True)
    allowed_warehouse_ids = models.JSONField("انبارهای مجاز", default=list, blank=True)
    can_change_sale_price = models.BooleanField("اجازهٔ تغییر قیمت فروش", default=True)
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "عضویت کسب‌وکار"
        verbose_name_plural = "عضویت‌های کسب‌وکار"
        constraints = [
            models.UniqueConstraint(
                fields=["business", "user"], name="uq_membership_business_user"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user} @ {self.business} ({self.role.code})"

    def effective_permissions(self) -> set[str]:
        if not self.is_active:
            return set()
        perms = set(self.role.permissions or [])
        perms.update(self.extra_permissions or [])
        perms.difference_update(self.revoked_permissions or [])
        return perms


class SettingChange(models.Model):
    """Immutable log of business setting changes with mandatory reason (Section 1.1 & 4.2)."""

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="setting_changes"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="setting_changes",
    )
    setting_key = models.CharField("کلید تنظیم", max_length=100)
    old_value = models.JSONField("مقدار قبلی", null=True, blank=True)
    new_value = models.JSONField("مقدار جدید", null=True, blank=True)
    reason = models.TextField("دلیل تغییر")
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "تغییر تنظیمات"
        verbose_name_plural = "تاریخچه تغییرات تنظیمات"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=GreaterThan(Length(Trim("reason")), 0),
                name="ck_setting_change_reason_nonempty",
            ),
        ]

    def clean(self) -> None:
        if not (self.reason or "").strip():
            raise ValidationError({"reason": "ذکر دلیل تغییر تنظیمات الزامی است."})

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("SettingChange records are immutable.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("SettingChange records cannot be deleted.")


class ImmutableAuditQuerySet(models.QuerySet):
    """Prevents bulk update or delete on AuditEvent."""

    def update(self, **kwargs):
        raise ValidationError("AuditEvent records are immutable and cannot be updated.")

    def delete(self):
        raise ValidationError("AuditEvent records are immutable and cannot be deleted.")


class ImmutableAuditManager(models.Manager.from_queryset(ImmutableAuditQuerySet)):
    pass


class AuditEvent(models.Model):
    """Append-only audit log (including rejected 403/control attempts outside rollback)."""

    STATUS_SUCCESS = "success"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [
        (STATUS_SUCCESS, "موفق"),
        (STATUS_REJECTED, "ردشده"),
    ]

    business = models.ForeignKey(
        Business,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    event_type = models.CharField("نوع رویداد", max_length=64, db_index=True)
    status = models.CharField(
        "وضعیت",
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_SUCCESS,
        db_index=True,
    )
    resource_type = models.CharField("نوع موجودیت", max_length=64, blank=True, default="")
    resource_id = models.CharField("شناسه موجودیت", max_length=64, blank=True, default="")
    flags = models.JSONField("پرچم‌ها", default=list, blank=True)
    details = models.JSONField("جزئیات", default=dict, blank=True)
    ip_address = models.GenericIPAddressField("آدرس IP", null=True, blank=True)
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True, db_index=True)

    objects = ImmutableAuditManager()

    class Meta:
        verbose_name = "سابقهٔ فعالیت کاربر"
        verbose_name_plural = "سوابق فعالیت کاربران"
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("AuditEvent records are immutable.")
        self.details = sanitize_audit_details(self.details or {})
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("AuditEvent records cannot be deleted.")

    def __str__(self) -> str:
        return f"[{self.status}] {self.event_type} ({self.created_at:%Y-%m-%d %H:%M})"


class DocumentCounter(models.Model):
    """Per-(business, doc_type, fiscal_year_id) atomic document numbering counter."""

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="document_counters"
    )
    doc_type = models.CharField("نوع سند", max_length=32)
    fiscal_year_id = models.BigIntegerField("شناسه سال مالی")
    last_number = models.PositiveBigIntegerField("آخرین شماره", default=0)

    class Meta:
        verbose_name = "شمارنده سند"
        verbose_name_plural = "شمارنده‌های اسناد"
        constraints = [
            models.UniqueConstraint(
                fields=["business", "doc_type", "fiscal_year_id"],
                name="uq_doc_counter_biz_type_fy",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.business_id}:{self.doc_type}:{self.fiscal_year_id}={self.last_number}"

    @classmethod
    def next_number(cls, business_id: int, doc_type: str, fiscal_year_id: int) -> int:
        """Atomically increment and return next number via PostgreSQL ON CONFLICT."""
        if not doc_type or not str(doc_type).strip():
            raise ValueError("doc_type must be non-empty")
        table = cls._meta.db_table
        sql = f"""
            INSERT INTO {table} (business_id, doc_type, fiscal_year_id, last_number)
            VALUES (%s, %s, %s, 1)
            ON CONFLICT (business_id, doc_type, fiscal_year_id)
            DO UPDATE SET last_number = {table}.last_number + 1
            RETURNING last_number
        """
        with connection.cursor() as cursor:
            cursor.execute(sql, [business_id, doc_type, fiscal_year_id])
            row = cursor.fetchone()
        return int(row[0])


class IdempotencyKey(models.Model):
    """Concurrency-safe idempotency slot table (Fix-13)."""

    business = models.ForeignKey(
        Business, on_delete=models.PROTECT, related_name="idempotency_keys"
    )
    key = models.CharField("کلید یکتایی", max_length=128)
    request_hash = models.CharField("هش درخواست", max_length=64)
    result_type = models.CharField("نوع نتیجه", max_length=32, blank=True, default="")
    result_id = models.BigIntegerField("شناسه نتیجه", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "کلید یکتایی"
        verbose_name_plural = "کلیدهای یکتایی"
        constraints = [
            models.UniqueConstraint(
                fields=["business", "key"],
                name="uq_core_idempotency_key",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.business_id}:{self.key} -> {self.result_type}#{self.result_id}"


def _attachment_path(instance, filename: str) -> str:
    import uuid as _uuid
    from pathlib import Path as _Path

    ext = _Path(filename).suffix.lower()[:8]
    return f"attachments/{instance.business_id}/{instance.doc_type}/{_uuid.uuid4().hex}{ext}"


class Attachment(models.Model):
    """Batch 4: a photo or PDF attached to any document (invoice, receipt, future module docs).

    doc_type uses the same prefixes as apps.core.doclinks ("invoice", "cash_tx", …). Files are
    served only through a permission-checked view, never as public media.
    """

    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="attachments")
    doc_type = models.CharField("نوع سند", max_length=32, db_index=True)
    doc_id = models.PositiveBigIntegerField("شناسهٔ سند", db_index=True)
    file = models.FileField("فایل", upload_to=_attachment_path, max_length=255)
    original_name = models.CharField("نام فایل", max_length=200, blank=True, default="")
    content_type = models.CharField("نوع فایل", max_length=100, blank=True, default="")
    size = models.PositiveIntegerField("اندازه (بایت)", default=0)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "پیوست"
        verbose_name_plural = "پیوست‌ها"
        ordering = ["id"]


class Reminder(models.Model):
    """Batch 5: «یادآوری» on a document — e.g. the customer promised to pay on a date.

    Separate from the document so it can be changed or switched off after posting (posted rows
    are immutable). Generic doc_type/doc_id like Attachment: invoices now, cheques and CRM later.
    """

    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="reminders")
    doc_type = models.CharField("نوع سند", max_length=32, db_index=True)
    doc_id = models.PositiveBigIntegerField("شناسهٔ سند", db_index=True)
    due_date = models.DateField("تاریخ موعد", db_index=True)
    days_before = models.PositiveSmallIntegerField("چند روز قبل یادآوری شود", default=2)
    note = models.CharField("یادداشت", max_length=200, blank=True, default="")
    is_active = models.BooleanField("روشن", default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "یادآوری"
        verbose_name_plural = "یادآوری‌ها"
        ordering = ["due_date", "id"]
        constraints = [
            models.UniqueConstraint(fields=["business", "doc_type", "doc_id"], name="uq_reminder_doc"),
        ]


class DashboardAlertDismissal(models.Model):
    """Phase 1 UI redesign: a per-user, per-business dismissal of a dashboard alert.

    The dismissal stays valid only while the underlying condition is unchanged:
    aggregate alerts carry a ``signature`` (sorted culprit ids at dismiss time);
    if the current signature differs, or the condition cleared, the dismissal is
    pruned lazily at dashboard load (see apps/core/dashboard_alerts.py).
    No AuditEvent is recorded: dismissing is a personal UI preference, not a
    financial action; this table itself is the record.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="dashboard_dismissals"
    )
    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="dashboard_dismissals")
    alert_type = models.CharField("نوع هشدار", max_length=32, db_index=True)
    entity_key = models.CharField("شناسهٔ موجودیت", max_length=64, null=True, blank=True)
    # CodeRabbit review 3 on PR #5 (Stability): the signature is the sorted,
    # comma-joined culprit ids — with 200 provisional lines it is ~693 chars,
    # over the old 512-char CharField, so PostgreSQL rejected the insert and
    # dismiss failed with 500. A TextField stores the whole signature; it is
    # compared whole, never truncated.
    signature = models.TextField("امضای وضعیت", blank=True, default="")
    dismissed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "بستن هشدار پیشخوان"
        verbose_name_plural = "بستن‌های هشدار پیشخوان"
        ordering = ["-dismissed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "user", "alert_type", "entity_key"],
                name="uq_dashboard_dismissal",
                # NULL entity_key (aggregate alerts) must still collide: without
                # this, PostgreSQL treats NULLs as distinct and the same alert
                # could be dismissed twice.
                nulls_distinct=False,
            ),
        ]

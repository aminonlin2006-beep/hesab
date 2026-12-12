"""Domain services for core permissions, audit logging, and business settings."""

from __future__ import annotations

import datetime
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from apps.core.models import (
    AuditEvent,
    Business,
    BusinessMembership,
    SettingChange,
    User,
)
from apps.core.permissions import (
    PERM_CHANGE_NEGATIVE_POLICY,
    PERM_LOCK_AND_CLOSE,
    PERM_MANAGE_SETTINGS,
)

EDITABLE_BUSINESS_SETTINGS: tuple[str, ...] = (
    "display_currency",
    "fiscal_year_start_month",
    "fiscal_year_start_day",
    "lock_date",
    "negative_inventory_policy",
    "default_opening_account_code",
    "default_closing_equity_account_code",
    "pos_settlement_account_code",
    "doc_number_prefixes",
    "operator_discount_cap_pct",
    "simple_mode",
    "auto_settle",
    "vat_enabled",
    "modian_enabled",
    "modian_certificate_declared",
    "payroll_enabled",
    "production_enabled",
    "work_management_enabled",
    "ai_assistant_enabled",
    "modules",
)

SETTING_LABELS: dict[str, str] = {
    "display_currency": "واحد نمایش پول",
    "fiscal_year_start_month": "ماه شروع سال مالی",
    "fiscal_year_start_day": "روز شروع سال مالی",
    "lock_date": "تاریخ قفل اسناد",
    "negative_inventory_policy": "سیاست موجودی منفی",
    "default_opening_account_code": "حساب افتتاحیهٔ پیش‌فرض",
    "default_closing_equity_account_code": "حساب بستن سال مالی",
    "pos_settlement_account_code": "حساب تسویهٔ کارتخوان",
    "doc_number_prefixes": "پیشوند شمارهٔ اسناد",
    "operator_discount_cap_pct": "سقف تخفیف اپراتور (درصد)",
    "simple_mode": "حالت ساده",
    "auto_settle": "تسویهٔ خودکار",
    "vat_enabled": "مالیات بر ارزش افزوده",
    "modian_enabled": "آماده‌سازی سامانهٔ مؤدیان",
    "modian_certificate_declared": "اعلام داشتن گواهی مؤدیان",
    "payroll_enabled": "حقوق و دستمزد",
    "production_enabled": "تولید و بهای تمام‌شده",
    "work_management_enabled": "مدیریت کار و کارگر",
    "ai_assistant_enabled": "دستیار هوشمند",
    "modules": "ماژول‌ها",
    "logo": "لوگوی کسب‌وکار",
}

_SETTING_VALUE_LABELS = {"block": "مسدود", "allow": "مجاز", "True": "روشن", "False": "خاموش", "toman": "تومان", "rial": "ریال"}


def setting_display(key: str, value: object) -> tuple[str, str]:
    """Persian label + display value for a setting-change history row (B-08)."""
    from apps.core.types import to_persian_digits

    label = SETTING_LABELS.get(key, "تنظیمات")
    if value is None or value == "" or value == "None":
        return label, "—"
    text = _SETTING_VALUE_LABELS.get(str(value), str(value))
    return label, to_persian_digits(text)


def extract_client_ip(request: Any) -> str | None:
    """Best-effort client IP extraction without logging sensitive headers."""
    if request is None:
        return None
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def record_audit_event(
    *,
    event_type: str,
    status: str = AuditEvent.STATUS_SUCCESS,
    business: Business | None = None,
    actor: User | None = None,
    resource_type: str = "",
    resource_id: str = "",
    flags: list[str] | None = None,
    details: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> AuditEvent:
    """Create an immutable AuditEvent record (sanitized automatically)."""
    return AuditEvent.objects.create(
        business=business,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        event_type=event_type,
        status=status,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id else "",
        flags=list(flags or []),
        details=dict(details or {}),
        ip_address=ip_address,
    )


def get_active_membership(user: User, business: Business) -> BusinessMembership | None:
    """Return active membership for user in business, or None."""
    if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return None
    return (
        BusinessMembership.objects.select_related("role", "business")
        .filter(user=user, business=business, is_active=True)
        .first()
    )


def has_business_permission(user: User, business: Business, perm_code: str) -> bool:
    """Server-side permission check (superusers bypass only if explicitly active)."""
    if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    membership = get_active_membership(user, business)
    if membership is None:
        return bool(user.is_superuser)
    return perm_code in membership.effective_permissions()


def require_business_permission(
    user: User,
    business: Business,
    perm_code: str,
    *,
    resource_type: str = "",
    resource_id: str = "",
    ip_address: str | None = None,
    action_label: str = "",
) -> None:
    """Enforce server-side permission; log rejected AuditEvent if denied.

    Must be called outside an atomic() block that rolls back on PermissionDenied
    (or caught outside atomic() so the AuditEvent persists).
    """
    if has_business_permission(user, business, perm_code):
        return

    record_audit_event(
        event_type="permission_denied",
        status=AuditEvent.STATUS_REJECTED,
        business=business,
        actor=user,
        resource_type=resource_type,
        resource_id=resource_id,
        details={
            "required_permission": perm_code,
            "action": action_label or perm_code,
        },
        ip_address=ip_address,
    )
    raise PermissionDenied(f"Missing required permission: {perm_code}")


def _serialize_setting_value(value: Any) -> Any:
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    return value


def update_business_settings(
    *,
    business: Business,
    actor: User,
    updates: dict[str, Any],
    reason: str,
    ip_address: str | None = None,
) -> list[SettingChange]:
    """Update Business settings atomically with permission checks, SettingChange, and AuditEvent.

    Note: Permission and validation rejections record an AuditEvent outside atomic()
    so rejected attempts survive rollback (Section 4.2, T-20).
    """
    try:
        require_business_permission(
            actor,
            business,
            PERM_MANAGE_SETTINGS,
            resource_type="Business",
            resource_id=str(business.pk),
            ip_address=ip_address,
            action_label="update_business_settings",
        )
        if "negative_inventory_policy" in updates:
            require_business_permission(
                actor,
                business,
                PERM_CHANGE_NEGATIVE_POLICY,
                resource_type="Business",
                resource_id=str(business.pk),
                ip_address=ip_address,
                action_label="change_negative_inventory_policy",
            )
        if "lock_date" in updates:
            require_business_permission(
                actor,
                business,
                PERM_LOCK_AND_CLOSE,
                resource_type="Business",
                resource_id=str(business.pk),
                ip_address=ip_address,
                action_label="change_lock_date",
            )
    except PermissionDenied:
        if transaction.get_connection().in_atomic_block:
            # Caller wrapped in atomic(); caller must also avoid rollback swallowing,
            # but normally callers invoke this outside atomic() (ATOMIC_REQUESTS=False).
            pass
        raise

    clean_reason = (reason or "").strip()
    if not clean_reason:
        record_audit_event(
            event_type="setting_change_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="Business",
            resource_id=str(business.pk),
            details={"error": "دلیل تغییر تنظیمات الزامی است."},
            ip_address=ip_address,
        )
        raise ValidationError({"reason": "ذکر دلیل تغییر تنظیمات الزامی است."})

    unknown_keys = set(updates.keys()) - set(EDITABLE_BUSINESS_SETTINGS)
    if unknown_keys:
        raise ValidationError(f"Unknown setting keys: {sorted(unknown_keys)}")

    changes: list[SettingChange] = []
    with transaction.atomic():
        locked_biz = Business.objects.select_for_update().get(pk=business.pk)
        dirty_fields: list[str] = []

        for key, new_val in updates.items():
            old_val = getattr(locked_biz, key)
            if old_val != new_val:
                setattr(locked_biz, key, new_val)
                dirty_fields.append(key)
                changes.append(
                    SettingChange(
                        business=locked_biz,
                        actor=actor,
                        setting_key=key,
                        old_value=_serialize_setting_value(old_val),
                        new_value=_serialize_setting_value(new_val),
                        reason=clean_reason,
                    )
                )

        if dirty_fields:
            locked_biz.full_clean()
            locked_biz.save(update_fields=[*dirty_fields, "updated_at"])
            for change in changes:
                change.save()

            record_audit_event(
                event_type="setting_changed",
                status=AuditEvent.STATUS_SUCCESS,
                business=locked_biz,
                actor=actor,
                resource_type="Business",
                resource_id=str(locked_biz.pk),
                details={
                    "changed_keys": dirty_fields,
                    "reason": clean_reason,
                    "changes": [
                        {
                            "key": c.setting_key,
                            "old": c.old_value,
                            "new": c.new_value,
                        }
                        for c in changes
                    ],
                },
                ip_address=ip_address,
            )

    business.refresh_from_db()
    return changes


_dashboard_provider = None


def register_dashboard_provider(fn) -> None:
    """Register reporting dashboard data provider without violating core->reporting dependency."""
    global _dashboard_provider
    _dashboard_provider = fn


def get_dashboard_data(business: Business, user: User, perms: set[str]) -> dict:
    """Return dashboard KPIs, alerts, and recent docs from the registered provider."""
    if _dashboard_provider is None or business is None:
        return {}
    return _dashboard_provider(business, user, perms)

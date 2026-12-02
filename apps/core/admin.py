"""Django admin configuration for core models (AuditEvent & SettingChange strictly read-only)."""

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from apps.core.models import (
    AuditEvent,
    Business,
    BusinessMembership,
    DocumentCounter,
    Role,
    SettingChange,
    User,
)


class ReadOnlyAdminMixin:
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ("username", "display_name", "email", "is_active", "is_staff")
    fieldsets = BaseUserAdmin.fieldsets + (
        ("اطلاعات تکمیلی", {"fields": ("display_name",)}),
    )


@admin.register(Business)
class BusinessAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("name", "code", "display_currency", "negative_inventory_policy", "lock_date", "is_active")
    search_fields = ("name", "code")


@admin.register(Role)
class RoleAdmin(admin.ModelAdmin):
    list_display = ("code", "title")


@admin.register(BusinessMembership)
class BusinessMembershipAdmin(admin.ModelAdmin):
    list_display = ("business", "user", "role", "is_active", "created_at")
    list_filter = ("business", "role", "is_active")


@admin.register(SettingChange)
class SettingChangeAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("created_at", "business", "actor", "setting_key", "reason")
    list_filter = ("business", "setting_key")
    readonly_fields = ("business", "actor", "setting_key", "old_value", "new_value", "reason", "created_at")


@admin.register(AuditEvent)
class AuditEventAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("created_at", "business", "actor", "event_type", "status", "resource_type", "resource_id")
    list_filter = ("business", "status", "event_type")
    readonly_fields = (
        "business",
        "actor",
        "event_type",
        "status",
        "resource_type",
        "resource_id",
        "flags",
        "details",
        "ip_address",
        "created_at",
    )


@admin.register(DocumentCounter)
class DocumentCounterAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("business", "doc_type", "fiscal_year_id", "last_number")
    list_filter = ("business", "doc_type")

"""Admin registrations for ledger models."""

from django.contrib import admin

from apps.core.admin import ReadOnlyAdminMixin
from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine


@admin.register(FiscalYear)
class FiscalYearAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("name", "business", "start_date", "end_date", "status")
    list_filter = ("business", "status")


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "business", "level", "normal_balance", "is_postable", "is_system", "is_active")
    list_filter = ("business", "level", "is_system", "is_active")
    search_fields = ("code", "name")


class JournalLineInline(admin.TabularInline):
    model = JournalLine
    extra = 0
    readonly_fields = ("line_no", "account", "debit", "credit", "description", "dimension_type", "dimension_id")


@admin.register(JournalEntry)
class JournalEntryAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("number", "business", "fiscal_year", "effective_date", "status", "entry_role", "rule_code")
    list_filter = ("business", "fiscal_year", "status", "entry_role")
    inlines = [JournalLineInline]

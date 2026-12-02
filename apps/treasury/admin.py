from django.contrib import admin

from apps.core.admin import ReadOnlyAdminMixin
from apps.treasury.models import (
    Allocation,
    CashMovement,
    CashTransaction,
    FinancialAccount,
    OpeningBatch,
    OpeningBatchLine,
    PartyAdjustment,
)


@admin.register(FinancialAccount)
class FinancialAccountAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "account_type", "negative_balance_policy", "is_active")
    list_filter = ("business", "account_type", "negative_balance_policy", "is_active")


@admin.register(CashMovement)
class CashMovementAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("effective_date", "financial_account", "bucket", "direction", "amount_rial", "method")
    list_filter = ("business", "bucket", "direction", "method")


class OpeningBatchLineInline(ReadOnlyAdminMixin, admin.TabularInline):
    model = OpeningBatchLine
    extra = 0


@admin.register(OpeningBatch)
class OpeningBatchAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("business", "fiscal_year", "effective_date", "status", "journal_entry")
    list_filter = ("business", "status")
    inlines = [OpeningBatchLineInline]


@admin.register(CashTransaction)
class CashTransactionAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("tx_type", "number", "business", "effective_date", "amount_rial", "status")
    list_filter = ("business", "tx_type", "status", "method")


@admin.register(Allocation)
class AllocationAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("business", "source_type", "source_id", "target_type", "target_id", "amount_rial", "status")
    list_filter = ("business", "source_type", "target_type", "status")


@admin.register(PartyAdjustment)
class PartyAdjustmentAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("business", "number", "party", "account_code", "direction", "amount_rial", "status")
    list_filter = ("business", "account_code", "direction", "status")

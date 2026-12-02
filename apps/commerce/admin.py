from django.contrib import admin

from apps.commerce.models import (
    Invoice,
    InvoiceLine,
    OpeningPartyBalance,
    Party,
    ProvisionalCostSettlement,
)
from apps.core.admin import ReadOnlyAdminMixin


@admin.register(Party)
class PartyAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "is_customer", "is_vendor", "is_system", "is_active")
    list_filter = ("business", "is_customer", "is_vendor", "is_system", "is_active")
    search_fields = ("name", "phone")


@admin.register(OpeningPartyBalance)
class OpeningPartyBalanceAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("party", "account_code", "direction", "amount_rial", "effective_date", "status")
    list_filter = ("business", "account_code", "status")


class InvoiceLineInline(ReadOnlyAdminMixin, admin.TabularInline):
    model = InvoiceLine
    extra = 0


@admin.register(InvoiceLine)
class InvoiceLineAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("invoice", "line_no", "item", "qty_milli", "net_amount_rial")


@admin.register(Invoice)
class InvoiceAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("invoice_type", "number", "business", "party", "effective_date", "net_total_rial", "status")
    list_filter = ("business", "invoice_type", "status")
    inlines = [InvoiceLineInline]


@admin.register(ProvisionalCostSettlement)
class ProvisionalCostSettlementAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("business", "sale_line", "kind", "qty_milli", "diff_rial", "status")
    list_filter = ("business", "kind", "status")

from django.contrib import admin

from apps.commerce.models import Invoice, InvoiceLine, OpeningPartyBalance, Party


@admin.register(Party)
class PartyAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "is_customer", "is_vendor", "is_system", "is_active")
    list_filter = ("business", "is_customer", "is_vendor", "is_system", "is_active")
    search_fields = ("name", "phone")


@admin.register(OpeningPartyBalance)
class OpeningPartyBalanceAdmin(admin.ModelAdmin):
    list_display = ("party", "account_code", "direction", "amount_rial", "effective_date", "status")
    list_filter = ("business", "account_code", "status")


class InvoiceLineInline(admin.TabularInline):
    model = InvoiceLine
    extra = 0


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ("invoice_type", "number", "business", "party", "effective_date", "net_total_rial", "status")
    list_filter = ("business", "invoice_type", "status")
    inlines = [InvoiceLineInline]

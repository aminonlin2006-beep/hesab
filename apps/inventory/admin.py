from django.contrib import admin

from apps.core.admin import ReadOnlyAdminMixin
from apps.inventory.models import (
    Item,
    StockBalance,
    StockMovement,
    UnitConversion,
    Warehouse,
)


@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "is_default", "is_active")
    list_filter = ("business", "is_active")


@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "business", "item_type", "base_unit", "default_sale_price", "negative_stock_policy", "is_active")
    list_filter = ("business", "item_type", "negative_stock_policy", "is_active")
    search_fields = ("code", "name", "barcode")


@admin.register(UnitConversion)
class UnitConversionAdmin(admin.ModelAdmin):
    list_display = ("item", "unit_name", "factor_milli")


@admin.register(StockBalance)
class StockBalanceAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("item", "warehouse", "qty_milli", "value_rial", "last_purchase_unit_cost")


@admin.register(StockMovement)
class StockMovementAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("effective_date", "item", "movement_type", "direction", "qty_milli", "value_rial")
    list_filter = ("business", "movement_type", "direction")

"""Batch 5-C: «کالای رو به اتمام» — goods whose stock is at or below their reorder point."""
from __future__ import annotations

from django.db.models import Sum

from apps.core.types import format_qty_milli


def low_stock_items(business, limit: int = 8) -> list[dict]:
    from apps.inventory.models import Item, StockBalance

    items = list(Item.objects.filter(business=business, is_active=True, item_type=Item.TYPE_GOODS,
                                     reorder_point_milli__gt=0).order_by("name"))
    if not items:
        return []
    stock = {
        row["item_id"]: int(row["q"] or 0)
        for row in StockBalance.objects.filter(business=business, item__in=items)
        .values("item_id").annotate(q=Sum("qty_milli"))
    }
    out = []
    for it in items:
        qty = stock.get(it.id, 0)
        if qty <= it.reorder_point_milli:
            out.append({"id": it.id, "name": it.name, "qty": format_qty_milli(qty), "unit": it.base_unit,
                        "reorder": format_qty_milli(it.reorder_point_milli), "short": qty <= 0})
    out.sort(key=lambda r: (not r["short"], r["name"]))
    return out[:limit]

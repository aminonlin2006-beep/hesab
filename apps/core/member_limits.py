"""Batch 5-B: per-member limits set on «کاربران و دسترسی‌ها».

* allowed_financial_account_ids – the cash boxes / bank accounts a member may use (empty = all).
* allowed_warehouse_ids – the warehouses a member may use (empty = all).
* can_change_sale_price – off: on sales invoices the price of an item must stay its default price.

Managers are never limited. The checks raise ValidationError so forms show a clear message;
services call them too, so a limit cannot be skipped by posting the form by hand.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError

from apps.core.permissions import ROLE_MANAGER


def membership_for(user, business):
    from apps.core.models import BusinessMembership

    if user is None or business is None or not getattr(user, "pk", None):
        return None
    return (
        BusinessMembership.objects.select_related("role")
        .filter(business=business, user=user, is_active=True)
        .first()
    )


def _limited(membership) -> bool:
    return membership is not None and membership.role.code != ROLE_MANAGER


def _ids(raw) -> set[int]:
    out: set[int] = set()
    for value in raw or []:
        try:
            out.add(int(value))
        except (TypeError, ValueError):
            continue
    return out


def allowed_financial_account_ids(user, business) -> set[int] | None:
    """None = no limit."""
    m = membership_for(user, business)
    if not _limited(m):
        return None
    ids = _ids(m.allowed_financial_account_ids)
    return ids or None


def allowed_warehouse_ids(user, business) -> set[int] | None:
    m = membership_for(user, business)
    if not _limited(m):
        return None
    ids = _ids(m.allowed_warehouse_ids)
    return ids or None


def filter_financial_accounts(queryset, user, business):
    allowed = allowed_financial_account_ids(user, business)
    return queryset if allowed is None else queryset.filter(pk__in=allowed)


def check_financial_account_allowed(user, business, financial_account) -> None:
    if financial_account is None:
        return
    allowed = allowed_financial_account_ids(user, business)
    fa_id = getattr(financial_account, "pk", financial_account)
    if allowed is not None and fa_id not in allowed:
        name = getattr(financial_account, "name", "")
        raise ValidationError(f"شما اجازهٔ کار با «{name}» را ندارید." if name else "شما اجازهٔ کار با این صندوق یا حساب بانکی را ندارید.")


def check_warehouse_allowed(user, business, warehouse) -> None:
    if warehouse is None:
        return
    allowed = allowed_warehouse_ids(user, business)
    wh_id = getattr(warehouse, "pk", warehouse)
    if allowed is not None and wh_id not in allowed:
        raise ValidationError("شما اجازهٔ کار با این انبار را ندارید.")


def can_change_sale_price(user, business) -> bool:
    m = membership_for(user, business)
    if not _limited(m):
        return True
    return bool(m.can_change_sale_price)


def check_sale_prices(user, business, invoice_type: str, lines) -> None:
    """A member without «تغییر قیمت فروش» must keep each item's default sale price (per its unit)."""
    if invoice_type != "sales" or can_change_sale_price(user, business):
        return
    from apps.inventory.models import Item, UnitConversion

    for idx, line in enumerate(lines, start=1):
        item_ref = getattr(line, "item", None)
        if item_ref is None:
            continue
        item = item_ref if isinstance(item_ref, Item) else Item.objects.filter(business=business, pk=item_ref).first()
        if item is None:
            continue
        expected = int(item.default_sale_price or 0)
        if expected <= 0:
            continue  # no price defined for the item: nothing to keep
        unit_name = (getattr(line, "unit_name", "") or "").strip()
        if unit_name and unit_name != item.base_unit:
            uc = UnitConversion.objects.filter(item=item, unit_name=unit_name).first()
            if uc is not None:
                expected = expected * uc.factor_milli // 1000
        if int(getattr(line, "unit_price_rial", 0) or 0) != expected:
            raise ValidationError(
                f"ردیف {idx}: شما اجازهٔ تغییر قیمت فروش را ندارید؛ قیمت «{item.name}» باید همان قیمت فروش تعریف‌شده باشد."
            )

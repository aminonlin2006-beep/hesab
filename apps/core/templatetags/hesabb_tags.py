"""Template filters for Persian digits, money formatting, and Jalali dates."""

from django import template

from apps.core.types import format_jalali, format_money, format_qty_milli, to_persian_digits

register = template.Library()


@register.filter
def fa_qty(qty_milli) -> str:
    if qty_milli is None:
        return "—"
    return format_qty_milli(int(qty_milli), persian_digits=True).translate(_FA_SEPARATORS)


@register.filter
def fa_digits(value) -> str:
    if value is None:
        return ""
    return to_persian_digits(str(value))


@register.filter
def fa_jalali(value) -> str:
    if value is None:
        return "—"
    return format_jalali(value, persian_digits=True)


_FA_SEPARATORS = str.maketrans({",": "٬", ".": "٫"})


@register.filter
def fa_amount(rials, unit: str = "toman") -> str:
    """Return only the displayed amount, without the currency label."""
    if rials is None:
        return "—"
    formatted = format_money(int(rials), display_unit=unit or "toman", persian_digits=True)
    return formatted.rsplit(" ", 1)[0].translate(_FA_SEPARATORS)


@register.filter
def fa_money(rials, unit: str = "toman") -> str:
    if rials is None:
        return "—"
    return format_money(int(rials), display_unit=unit, persian_digits=True).translate(_FA_SEPARATORS)

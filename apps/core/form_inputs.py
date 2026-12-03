"""Parsing of amounts, quantities and dates typed into HTML forms (Fix-24).

Everything here turns raw form text into exact integers and raises
FormInputError with a Persian message on bad input. The underlying
parse_rial / parse_qty_milli used by API and imports are not changed.
"""

from __future__ import annotations

import datetime
import re

from django.core.exceptions import ValidationError

from apps.core.types import QtyMilli, Rial, jalali_to_gregorian, to_persian_digits

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")
_GROUPED = re.compile(r"\d{1,3}(?:[,٬]\d{3})+")

QTY_COMMA_MESSAGE = "برای اعشار از ممیز «٫» یا نقطه استفاده کنید"


class FormInputError(ValidationError):
    """A ValidationError whose message is always Persian and safe to show."""


def _clean(raw: str | None) -> str:
    return (raw or "").translate(_DIGITS).replace("‌", "").replace(" ", "").strip()


def _strip_grouping(number: str) -> str | None:
    """Remove thousands separators only when they form proper groups of three."""
    integer, dot, fraction = number.partition(".")
    if "," in integer or "٬" in integer:
        if not _GROUPED.fullmatch(integer):
            return None
        integer = integer.replace(",", "").replace("٬", "")
    if "," in fraction or "٬" in fraction or "،" in number:
        return None
    return integer + dot + fraction


def row_prefix(row: int | None) -> str:
    return f"ردیف {to_persian_digits(row)}: " if row else ""


def parse_form_amount(raw: str | None, unit: str, *, label: str = "مبلغ", row: int | None = None) -> Rial:
    """Amount typed in the display unit -> integer Rial. Toman allows one decimal digit (×10)."""
    text = _clean(raw)
    if text == "":
        return 0
    number = _strip_grouping(text)
    if number is None or not re.fullmatch(r"\d+(?:\.\d+)?", number):
        raise FormInputError(f"{row_prefix(row)}{label} نامعتبر است: «{raw}».")
    integer, _, fraction = number.partition(".")
    if unit == "toman":
        if len(fraction) > 1:
            raise FormInputError(f"{row_prefix(row)}{label} به تومان حداکثر یک رقم اعشار می‌پذیرد.")
        return int(integer) * 10 + (int(fraction) if fraction else 0)
    if fraction.strip("0"):
        raise FormInputError(f"{row_prefix(row)}{label} به ریال باید عدد صحیح باشد.")
    return int(integer)


def parse_form_qty(raw: str | None, *, label: str = "تعداد", row: int | None = None) -> QtyMilli:
    """Quantity typed in a form -> qty_milli. Any comma (",", "،") is rejected as ambiguous."""
    text = _clean(raw)
    if text == "":
        raise FormInputError(f"{row_prefix(row)}{label} را وارد کنید.")
    if "," in text or "،" in text:
        raise FormInputError(f"{row_prefix(row)}{QTY_COMMA_MESSAGE}.")
    number = _strip_grouping(text)
    if number is None or not re.fullmatch(r"\d+(?:\.\d{1,3})?", number):
        raise FormInputError(f"{row_prefix(row)}{label} نامعتبر است: «{raw}» (حداکثر سه رقم اعشار).")
    integer, _, fraction = number.partition(".")
    return int(integer) * 1000 + int((fraction + "000")[:3])


def parse_form_date(raw: str | None, *, label: str = "تاریخ") -> datetime.date:
    try:
        return jalali_to_gregorian((raw or "").strip())
    except (ValueError, TypeError) as exc:
        raise FormInputError(f"{label} نامعتبر است؛ مثل ۱۴۰۵/۰۹/۱۲ وارد کنید.") from exc


def parse_form_id(raw: str | None, *, missing_message: str) -> int:
    text = _clean(raw)
    if not text.isdigit():
        raise FormInputError(missing_message)
    return int(text)


def form_error_message(exc: Exception) -> str:
    """Persian message for any error raised while handling a form; never English text."""
    if isinstance(exc, ValidationError):
        if hasattr(exc, "message"):
            message = exc.message % exc.params if getattr(exc, "params", None) else exc.message
            return str(message)
        return "؛ ".join(str(m) for m in exc.messages)
    return "مقدار واردشده نامعتبر است. ورودی‌ها را بررسی کنید."

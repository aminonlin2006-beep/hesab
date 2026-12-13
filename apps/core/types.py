"""Exact monetary, quantity, rounding, digit, and Jalali date utilities."""

from __future__ import annotations

import datetime
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fractions import Fraction
from typing import TypeAlias
from zoneinfo import ZoneInfo

import jdatetime

Rial: TypeAlias = int
QtyMilli: TypeAlias = int

QTY_SCALE: int = 1000
TEHRAN_TZ = ZoneInfo("Asia/Tehran")

PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
ARABIC_DIGITS = "٠١٢٣٤٥٦٧٨٩"
ASCII_DIGITS = "0123456789"

_TO_ASCII_TRANS = str.maketrans(
    PERSIAN_DIGITS + ARABIC_DIGITS + "٬٫−–",
    ASCII_DIGITS + ASCII_DIGITS + ",.--",
)
_TO_PERSIAN_TRANS = str.maketrans(ASCII_DIGITS, PERSIAN_DIGITS)

_JALALI_RE = re.compile(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})$")


def _reject_float(value: object) -> None:
    if isinstance(value, float):
        raise TypeError("float is forbidden in financial and quantity calculations")


def normalize_digits(text: str) -> str:
    """Convert Persian and Arabic-Indic digits (and separators/minus) to ASCII."""
    if not isinstance(text, str):
        raise TypeError("normalize_digits expects a str")
    return text.translate(_TO_ASCII_TRANS).strip()


_SEARCH_TRANS = str.maketrans({
    "ي": "ی", "ك": "ک", "ى": "ی", "ة": "ه", "ؤ": "و", "إ": "ا", "أ": "ا",
    "\u200c": None, "\u200d": None, "\u0640": None, " ": None, "\t": None,
})


def normalize_search_text(text: str) -> str:
    """Canonical form for Persian search matching (B-03).

    ZWNJ/ZWJ/tatweel and whitespace are dropped and Arabic letter variants
    fold to Persian ones, so «تأمین‌کننده», «تأمینکننده» and «تامين كننده»
    all match each other; digits fold to ASCII. The database side uses
    apps.core.listing.persian_search_expr with the same rules.
    """
    if not isinstance(text, str):
        raise TypeError("normalize_search_text expects a str")
    return normalize_digits(text).translate(_SEARCH_TRANS).lower()


def to_persian_digits(value: str | int) -> str:
    """Convert ASCII digits in a string or integer to Persian digits."""
    return str(value).translate(_TO_PERSIAN_TRANS)


def round_half_up_abs(value: Decimal | Fraction | int | str) -> int:
    """Round half up on absolute value, then restore original sign (D-13).

    Examples:
        2.5  ->  3
        -2.5 -> -3
        -0.5 -> -1
        -0.4 ->  0
    """
    _reject_float(value)

    if isinstance(value, bool):
        raise TypeError("bool is not a valid numeric value")

    if isinstance(value, int):
        return value

    if isinstance(value, Fraction):
        if value == 0:
            return 0
        sign = -1 if value < 0 else 1
        abs_frac = abs(value)
        quotient, remainder = divmod(abs_frac.numerator, abs_frac.denominator)
        rounded = quotient + (1 if 2 * remainder >= abs_frac.denominator else 0)
        return 0 if rounded == 0 else sign * rounded

    if isinstance(value, str):
        cleaned = normalize_digits(value).replace(",", "")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid numeric string: {value!r}") from exc
    elif isinstance(value, Decimal):
        dec = value
    else:
        raise TypeError(f"Unsupported type for rounding: {type(value).__name__}")

    if not dec.is_finite():
        raise ValueError(f"Non-finite Decimal cannot be rounded: {value!r}")
    if dec == 0:
        return 0

    sign = -1 if dec < 0 else 1
    rounded_abs = int(abs(dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return 0 if rounded_abs == 0 else sign * rounded_abs


def parse_rial(value: int | str) -> Rial:
    """Parse an integer Rial amount from int or Persian/Arabic/ASCII string."""
    _reject_float(value)
    if isinstance(value, bool):
        raise TypeError("bool is not a valid Rial amount")
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        raise TypeError(f"Unsupported Rial input type: {type(value).__name__}")

    cleaned = normalize_digits(value).replace(",", "").strip()
    if not re.fullmatch(r"[+-]?\d+", cleaned):
        raise ValueError(f"Invalid integer Rial amount: {value!r}")
    return int(cleaned)


def parse_qty_milli(
    value: int | Decimal | str, *, integer_only: bool = False
) -> QtyMilli:
    """Parse a quantity into thousandths of base unit (qty_milli = qty * 1000)."""
    _reject_float(value)
    if isinstance(value, bool):
        raise TypeError("bool is not a valid quantity")

    if isinstance(value, int):
        milli = value * QTY_SCALE
    else:
        if isinstance(value, str):
            cleaned = normalize_digits(value).replace(",", "").strip()
            try:
                dec = Decimal(cleaned)
            except InvalidOperation as exc:
                raise ValueError(f"Invalid quantity string: {value!r}") from exc
        elif isinstance(value, Decimal):
            dec = value
        else:
            raise TypeError(f"Unsupported quantity type: {type(value).__name__}")

        if not dec.is_finite():
            raise ValueError(f"Non-finite quantity: {value!r}")
        scaled = dec * QTY_SCALE
        if scaled != scaled.to_integral_value():
            raise ValueError("Quantity precision cannot exceed 3 decimal places")
        milli = int(scaled)

    if integer_only and milli % QTY_SCALE != 0:
        raise ValueError("Integer-only item requires a whole-number quantity")
    return milli


def loose_milli(value: object) -> int:
    """Hours/quantities typed in a form or returned as JSON -> thousandths.

    Review 2026-12-13: replaces int(float(x) * 1000), which truncated
    (0.29 -> 289) and failed on Persian digits («۲٫۵»). Accepts str (Persian
    or ASCII digits), int, Decimal and JSON numbers; rounds half-up to three
    decimals. Raises ValueError on anything else.
    """
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ValueError("bool is not a quantity")
    if isinstance(value, float):
        dec = Decimal(repr(value))
    elif isinstance(value, (int, Decimal)):
        dec = Decimal(value)
    else:
        cleaned = normalize_digits(str(value)).replace(",", "").strip()
        try:
            dec = Decimal(cleaned or "0")
        except InvalidOperation as exc:
            raise ValueError(f"Invalid number: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite number: {value!r}")
    return int((dec * QTY_SCALE).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def milli_to_decimal(qty_milli: QtyMilli) -> Decimal:
    """Convert qty_milli (BIGINT) back to exact Decimal."""
    _reject_float(qty_milli)
    return (Decimal(qty_milli) / Decimal(QTY_SCALE)).normalize()


def multiply_qty_price_rial(qty_milli: QtyMilli, unit_price_rial: Rial) -> Rial:
    """Compute ROUND_HALF_UP((qty_milli / 1000) * unit_price_rial) cleanly."""
    _reject_float(qty_milli)
    _reject_float(unit_price_rial)
    return round_half_up_abs(Fraction(int(qty_milli) * int(unit_price_rial), QTY_SCALE))


def format_qty_milli(qty_milli: QtyMilli, *, persian_digits: bool = True) -> str:
    """Format qty_milli without trailing decimal zeros.

    Phase 1 UI redesign (audit §2.1 item 5): the sign is U+2212 MINUS SIGN,
    not ASCII hyphen-minus. In RTL rendering the hyphen-minus is placed
    after the number («۶۷۰- عدد») in some browsers/fonts, while the
    typographic minus stays before it («−۶۷۰ عدد»). Input parsing already
    accepts U+2212 (normalize_digits maps it back to "-"), and the same
    character is used for negative diffs in treasury/cash_count.py.
    Phase 5: format_money uses the same U+2212 sign for the same reason
    (negative balances rendered as «۶۷۰- تومان» in RTL).
    """
    sign = "−" if qty_milli < 0 else ""
    abs_m = abs(int(qty_milli))
    whole, frac = divmod(abs_m, QTY_SCALE)
    if frac == 0:
        formatted = f"{sign}{whole:,}"
    else:
        frac_str = f"{frac:03d}".rstrip("0")
        formatted = f"{sign}{whole:,}.{frac_str}"
    return to_persian_digits(formatted) if persian_digits else formatted


def format_money(
    rials: Rial,
    display_unit: str = "toman",
    *,
    persian_digits: bool = True,
) -> str:
    """Format integer Rials as Rial or Toman, always including the unit label (D-11)."""
    _reject_float(rials)
    amount = int(rials)
    sign = "−" if amount < 0 else ""
    abs_rials = abs(amount)

    if display_unit == "rial":
        text = f"{sign}{abs_rials:,} ریال"
    elif display_unit == "toman":
        tomans, rem = divmod(abs_rials, 10)
        if rem == 0:
            text = f"{sign}{tomans:,} تومان"
        else:
            # Owner decision 2026-12-13: no «٫۷ تومان». Show the whole toman
            # (half up) and, beside it, the exact amount in rial.
            shown = tomans + (1 if rem >= 5 else 0)
            text = f"{sign}{shown:,} تومان ({sign}{abs_rials:,} ریال)"
    else:
        raise ValueError(f"Unsupported display_unit: {display_unit!r}")

    return to_persian_digits(text) if persian_digits else text


def now_tehran() -> datetime.datetime:
    """Return timezone-aware current datetime in Asia/Tehran."""
    return datetime.datetime.now(tz=TEHRAN_TZ)


def today_tehran() -> datetime.date:
    """Return current calendar date in Asia/Tehran."""
    return now_tehran().date()


def jalali_to_gregorian(value: str | jdatetime.date) -> datetime.date:
    """Parse Jalali date string (supports Persian/Arabic digits) into Gregorian date."""
    if isinstance(value, jdatetime.date):
        return value.togregorian()
    if not isinstance(value, str):
        raise TypeError("jalali_to_gregorian expects a str or jdatetime.date")

    normalized = normalize_digits(value)
    match = _JALALI_RE.fullmatch(normalized)
    if not match:
        raise ValueError(f"Invalid Jalali date format: {value!r}")

    year, month, day = (int(part) for part in match.groups())
    return jdatetime.date(year, month, day).togregorian()


def gregorian_to_jalali(value: datetime.date | datetime.datetime) -> jdatetime.date:
    """Convert Gregorian date or datetime (normalized to Asia/Tehran) to Jalali date."""
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(TEHRAN_TZ)
        date_val = value.date()
    elif isinstance(value, datetime.date):
        date_val = value
    else:
        raise TypeError("gregorian_to_jalali expects a date or datetime")
    return jdatetime.date.fromgregorian(date=date_val)


def format_jalali(
    value: datetime.date | datetime.datetime | None,
    *,
    persian_digits: bool = True,
) -> str:
    """Format Gregorian date/datetime as YYYY/MM/DD Jalali string."""
    if value is None:
        return "—"
    j_date = gregorian_to_jalali(value)
    text = f"{j_date.year:04d}/{j_date.month:02d}/{j_date.day:02d}"
    return to_persian_digits(text) if persian_digits else text


# --------------------------------------------------------------------------- number to Persian words
_ONES = ("", "یک", "دو", "سه", "چهار", "پنج", "شش", "هفت", "هشت", "نه")
_TEENS = ("ده", "یازده", "دوازده", "سیزده", "چهارده", "پانزده", "شانزده", "هفده", "هجده", "نوزده")
_TENS = ("", "", "بیست", "سی", "چهل", "پنجاه", "شصت", "هفتاد", "هشتاد", "نود")
_HUNDREDS = ("", "صد", "دویست", "سیصد", "چهارصد", "پانصد", "ششصد", "هفتصد", "هشتصد", "نهصد")
_SCALES = ("", "هزار", "میلیون", "میلیارد", "هزار میلیارد", "میلیون میلیارد")


def _three_digits_to_words(n: int) -> list[str]:
    parts: list[str] = []
    hundreds, rest = divmod(n, 100)
    if hundreds:
        parts.append(_HUNDREDS[hundreds])
    if 10 <= rest < 20:
        parts.append(_TEENS[rest - 10])
    else:
        tens, ones = divmod(rest, 10)
        if tens:
            parts.append(_TENS[tens])
        if ones:
            parts.append(_ONES[ones])
    return parts


def number_to_persian_words(value: int) -> str:
    """Integer to Persian words: 6_710_000 -> «شش میلیون و هفتصد و ده هزار»."""
    _reject_float(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("number_to_persian_words expects an int")
    if value == 0:
        return "صفر"
    if value < 0:
        return "منفی " + number_to_persian_words(-value)
    groups: list[int] = []
    n = value
    while n:
        n, group = divmod(n, 1000)
        groups.append(group)
    if len(groups) > len(_SCALES):
        raise ValueError("number too large for words")
    chunks: list[str] = []
    for scale_index in range(len(groups) - 1, -1, -1):
        group = groups[scale_index]
        if not group:
            continue
        words = " و ".join(_three_digits_to_words(group))
        scale = _SCALES[scale_index]
        chunks.append(f"{words} {scale}" if scale else words)
    return " و ".join(chunks)


def amount_in_words(rials: Rial, display_unit: str = "toman") -> str:
    """Rial amount in words in the display unit (falls back to Rial when Toman has a fraction)."""
    _reject_float(rials)
    if display_unit == "toman" and int(rials) % 10 == 0:
        return f"{number_to_persian_words(int(rials) // 10)} تومان"
    return f"{number_to_persian_words(int(rials))} ریال"

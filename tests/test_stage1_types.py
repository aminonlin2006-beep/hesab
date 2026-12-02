"""Unit tests for apps/core/types.py (D-11, D-12, D-13, digits, Jalali dates)."""

import datetime
from decimal import Decimal
from fractions import Fraction
from zoneinfo import ZoneInfo

import pytest

from apps.core.types import (
    format_jalali,
    format_money,
    format_qty_milli,
    gregorian_to_jalali,
    jalali_to_gregorian,
    milli_to_decimal,
    multiply_qty_price_rial,
    normalize_digits,
    parse_qty_milli,
    parse_rial,
    round_half_up_abs,
    to_persian_digits,
)


class TestRoundingAndTypes:
    def test_round_half_up_abs_positive_and_negative(self):
        assert round_half_up_abs(Decimal("2.5")) == 3
        assert round_half_up_abs(Decimal("2.49")) == 2
        assert round_half_up_abs(Decimal("-2.5")) == -3
        assert round_half_up_abs(Decimal("-1.5")) == -2
        assert round_half_up_abs(Decimal("-0.5")) == -1
        assert round_half_up_abs(Decimal("-0.49")) == 0
        assert round_half_up_abs(Decimal("0")) == 0

    def test_round_half_up_abs_fraction_precision(self):
        assert round_half_up_abs(Fraction(100000, 3)) == 33333
        assert round_half_up_abs(Fraction(200000, 3)) == 66667
        assert round_half_up_abs(Fraction(-5, 2)) == -3

    def test_float_is_forbidden(self):
        with pytest.raises(TypeError):
            round_half_up_abs(1.5)
        with pytest.raises(TypeError):
            parse_rial(100.0)
        with pytest.raises(TypeError):
            parse_qty_milli(1.25)
        with pytest.raises(TypeError):
            multiply_qty_price_rial(1000, 100.5)

    def test_persian_and_arabic_digit_normalization(self):
        assert normalize_digits("۱۲۳٬۴۵۶") == "123,456"
        assert normalize_digits("١٤٠٥/٠٦/٣١") == "1405/06/31"
        assert to_persian_digits("1405/06/31") == "۱۴۰۵/۰۶/۳۱"

    def test_parse_rial(self):
        assert parse_rial("۱٬۲۵۰٬۰۰۰") == 1250000
        assert parse_rial("−۵۰۰") == -500
        assert parse_rial("١٠٠٠") == 1000
        with pytest.raises(ValueError):
            parse_rial("12.5")

    def test_qty_milli_conversions(self):
        assert parse_qty_milli("۲.۵") == 2500
        assert parse_qty_milli(Decimal("0.125")) == 125
        assert milli_to_decimal(2500) == Decimal("2.5")
        assert format_qty_milli(2500, persian_digits=False) == "2.5"
        assert format_qty_milli(3000) == "۳"

        with pytest.raises(ValueError):
            parse_qty_milli("1.5", integer_only=True)
        assert parse_qty_milli("۲", integer_only=True) == 2000

        with pytest.raises(ValueError):
            parse_qty_milli("1.2345")

    def test_multiply_qty_price_rial(self):
        assert multiply_qty_price_rial(1500, 1001) == 1502
        assert multiply_qty_price_rial(-1500, 1001) == -1502

    def test_format_money_always_includes_unit(self):
        toman_str = format_money(1_000_000, display_unit="toman")
        rial_str = format_money(1_000_000, display_unit="rial")
        assert "تومان" in toman_str
        assert "۱۰۰٬۰۰۰" in toman_str or "۱۰۰,۰۰۰" in toman_str
        assert "ریال" in rial_str


class TestJalaliDates:
    def test_jalali_to_gregorian_and_back(self):
        g_date = jalali_to_gregorian("۱۴۰۵/۰۶/۳۱")
        assert g_date == datetime.date(2026, 9, 22)
        j_date = gregorian_to_jalali(g_date)
        assert (j_date.year, j_date.month, j_date.day) == (1405, 6, 31)
        assert format_jalali(g_date) == "۱۴۰۵/۰۶/۳۱"

    def test_leap_year_validation(self):
        # 1403 is a Jalali leap year; 1404 is not
        assert jalali_to_gregorian("1403/12/30") == datetime.date(2025, 3, 20)
        with pytest.raises(ValueError):
            jalali_to_gregorian("1404/12/30")

    def test_tehran_timezone_boundary(self):
        # 2026-09-22 21:00 UTC is 2026-09-23 00:30 +03:30 (1405/07/01 in Tehran)
        utc_dt = datetime.datetime(2026, 9, 22, 21, 0, tzinfo=ZoneInfo("UTC"))
        assert format_jalali(utc_dt) == "۱۴۰۵/۰۷/۰۱"

"""Forms for login and business settings (with Jalali date & Persian digit support)."""

from __future__ import annotations

from django import forms
from django.contrib.auth.forms import AuthenticationForm

from apps.core.models import Business
from apps.core.types import format_jalali, jalali_to_gregorian, normalize_digits


class HesabbAuthenticationForm(AuthenticationForm):
    username = forms.CharField(
        label="نام کاربری",
        widget=forms.TextInput(
            attrs={
                "autofocus": True,
                "autocomplete": "username",
                "placeholder": "نام کاربری",
                "dir": "ltr",
            }
        ),
    )
    password = forms.CharField(
        label="رمز عبور",
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "current-password",
                "placeholder": "رمز عبور",
                "dir": "ltr",
            }
        ),
    )


class BusinessSettingsForm(forms.Form):
    display_currency = forms.ChoiceField(
        label="واحد نمایش پول",
        choices=Business.DISPLAY_CURRENCY_CHOICES,
    )
    fiscal_year_start_month = forms.IntegerField(
        label="ماه شروع سال مالی (۱ تا ۱۲)",
        min_value=1,
        max_value=12,
    )
    fiscal_year_start_day = forms.IntegerField(
        label="روز شروع سال مالی (۱ تا ۳۱)",
        min_value=1,
        max_value=31,
    )
    lock_date_jalali = forms.CharField(
        label="تاریخ قفل اسناد (شمسی، مثلاً ۱۴۰۵/۰۶/۳۱)",
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "۱۴۰۵/۰۶/۳۱", "dir": "ltr"}),
    )
    negative_inventory_policy = forms.ChoiceField(
        label="سیاست موجودی منفی کالا",
        choices=Business.NEGATIVE_INVENTORY_CHOICES,
    )
    default_opening_account_code = forms.CharField(
        label="کد حساب مقابل افتتاحیه",
        max_length=16,
    )
    default_closing_equity_account_code = forms.CharField(
        label="کد حساب مقصد سود و زیان",
        max_length=16,
    )
    pos_settlement_account_code = forms.ChoiceField(
        label="مقصد پیش‌فرض کارت‌خوان",
        choices=Business.POS_SETTLEMENT_CHOICES,
    )
    operator_discount_cap_pct = forms.CharField(
        label="سقف تخفیف اپراتور (درصد، خالی = نامحدود)",
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "خالی = نامحدود", "dir": "ltr"}),
    )
    reason = forms.CharField(
        label="دلیل تغییر تنظیمات (الزامی)",
        required=True,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": "دلیل تغییر را وارد کنید...",
            }
        ),
    )

    @classmethod
    def initial_from_business(cls, business: Business) -> dict[str, object]:
        return {
            "display_currency": business.display_currency,
            "fiscal_year_start_month": business.fiscal_year_start_month,
            "fiscal_year_start_day": business.fiscal_year_start_day,
            "lock_date_jalali": (
                format_jalali(business.lock_date, persian_digits=False)
                if business.lock_date
                else ""
            ),
            "negative_inventory_policy": business.negative_inventory_policy,
            "default_opening_account_code": business.default_opening_account_code,
            "default_closing_equity_account_code": business.default_closing_equity_account_code,
            "pos_settlement_account_code": business.pos_settlement_account_code,
            "operator_discount_cap_pct": (
                ""
                if business.operator_discount_cap_pct is None
                else str(business.operator_discount_cap_pct)
            ),
            "reason": "",
        }

    def clean_lock_date_jalali(self):
        raw = (self.cleaned_data.get("lock_date_jalali") or "").strip()
        if not raw:
            return None
        try:
            return jalali_to_gregorian(raw)
        except ValueError as exc:
            raise forms.ValidationError("تاریخ شمسی معتبر نیست (قالب صحیح: ۱۴۰۵/۰۶/۳۱).") from exc

    def clean_default_opening_account_code(self) -> str:
        return normalize_digits(self.cleaned_data["default_opening_account_code"])

    def clean_default_closing_equity_account_code(self) -> str:
        return normalize_digits(self.cleaned_data["default_closing_equity_account_code"])

    def clean_operator_discount_cap_pct(self):
        raw = normalize_digits(self.cleaned_data.get("operator_discount_cap_pct") or "")
        if not raw:
            return None
        if not raw.isdigit():
            raise forms.ValidationError("درصد باید عدد صحیح بین ۰ تا ۱۰۰ باشد.")
        val = int(raw)
        if not (0 <= val <= 100):
            raise forms.ValidationError("درصد باید بین ۰ تا ۱۰۰ باشد.")
        return val

    def clean_reason(self) -> str:
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("ذکر دلیل تغییر تنظیمات الزامی است.")
        return reason

    def to_updates_dict(self) -> dict[str, object]:
        cd = self.cleaned_data
        return {
            "display_currency": cd["display_currency"],
            "fiscal_year_start_month": cd["fiscal_year_start_month"],
            "fiscal_year_start_day": cd["fiscal_year_start_day"],
            "lock_date": cd["lock_date_jalali"],
            "negative_inventory_policy": cd["negative_inventory_policy"],
            "default_opening_account_code": cd["default_opening_account_code"],
            "default_closing_equity_account_code": cd["default_closing_equity_account_code"],
            "pos_settlement_account_code": cd["pos_settlement_account_code"],
            "operator_discount_cap_pct": cd["operator_discount_cap_pct"],
        }

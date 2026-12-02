"""Forms for Chart of Accounts, FiscalYear, Lock Date, Manual Journal Entry, and Reversal."""

from __future__ import annotations

from django import forms

from apps.core.types import jalali_to_gregorian, normalize_digits
from apps.ledger.models import Account


class SubsidiaryAccountForm(forms.Form):
    parent_code = forms.ChoiceField(label="حساب کل والد")
    code = forms.CharField(
        label="کد حساب معین (مثلاً ۶۱۰۹)",
        max_length=16,
        widget=forms.TextInput(attrs={"dir": "ltr", "placeholder": "6109"}),
    )
    name = forms.CharField(label="نام حساب", max_length=150)
    normal_balance = forms.ChoiceField(
        label="ماهیت حساب", choices=Account.NORMAL_BALANCE_CHOICES
    )

    def __init__(self, *args, business=None, **kwargs):
        super().__init__(*args, **kwargs)
        if business is not None:
            generals = Account.objects.filter(
                business=business, level=Account.LEVEL_GENERAL, is_active=True
            ).order_by("code")
            self.fields["parent_code"].choices = [
                (acc.code, f"{acc.code} - {acc.name}") for acc in generals
            ]

    def clean_code(self) -> str:
        code = normalize_digits(self.cleaned_data["code"])
        if not code.isdigit() or len(code) < 4:
            raise forms.ValidationError("کد معین باید عددی و دست‌کم ۴ رقمی باشد.")
        return code


class FiscalYearForm(forms.Form):
    name = forms.CharField(label="عنوان سال مالی (مثلاً ۱۴۰۵)", max_length=64)
    start_date_jalali = forms.CharField(
        label="تاریخ شروع (شمسی)",
        widget=forms.TextInput(attrs={"dir": "ltr", "placeholder": "۱۴۰۵/۰۱/۰۱"}),
    )
    end_date_jalali = forms.CharField(
        label="تاریخ پایان (شمسی)",
        widget=forms.TextInput(attrs={"dir": "ltr", "placeholder": "۱۴۰۵/۱۲/۲۹"}),
    )

    def clean_start_date_jalali(self):
        try:
            return jalali_to_gregorian(self.cleaned_data["start_date_jalali"])
        except ValueError as exc:
            raise forms.ValidationError("تاریخ شروع شمسی نامعتبر است.") from exc

    def clean_end_date_jalali(self):
        try:
            return jalali_to_gregorian(self.cleaned_data["end_date_jalali"])
        except ValueError as exc:
            raise forms.ValidationError("تاریخ پایان شمسی نامعتبر است.") from exc


class LockDateForm(forms.Form):
    lock_date_jalali = forms.CharField(
        label="تاریخ قفل اسناد (شمسی، خالی برای حذف قفل)",
        required=False,
        widget=forms.TextInput(attrs={"dir": "ltr", "placeholder": "۱۴۰۵/۰۶/۳۱"}),
    )
    reason = forms.CharField(
        label="دلیل تغییر تاریخ قفل (الزامی)",
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def clean_lock_date_jalali(self):
        raw = (self.cleaned_data.get("lock_date_jalali") or "").strip()
        if not raw:
            return None
        try:
            return jalali_to_gregorian(raw)
        except ValueError as exc:
            raise forms.ValidationError("تاریخ قفل شمسی نامعتبر است.") from exc

    def clean_reason(self) -> str:
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("ذکر دلیل الزامی است.")
        return reason


class ReverseEntryForm(forms.Form):
    effective_date_jalali = forms.CharField(
        label="تاریخ سند معکوس (شمسی)",
        widget=forms.TextInput(attrs={"dir": "ltr", "placeholder": "۱۴۰۵/۰۷/۰۱"}),
    )
    reason = forms.CharField(
        label="دلیل معکوس‌کردن (الزامی)",
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def clean_effective_date_jalali(self):
        try:
            return jalali_to_gregorian(self.cleaned_data["effective_date_jalali"])
        except ValueError as exc:
            raise forms.ValidationError("تاریخ شمسی نامعتبر است.") from exc

    def clean_reason(self) -> str:
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("ذکر دلیل معکوس‌کردن الزامی است.")
        return reason

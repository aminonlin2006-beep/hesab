"""Shared styling and money input for ModelForms of the later modules.

Review 2026-12-13 (M-H66, M-H73): the payroll and production forms rendered
Django's bare widgets (no frame, hard to see on a phone) and took every
amount in rial while the rest of the app takes the business display unit
(toman by default) — a ten-times error waiting to happen. ``HesabbModelForm``
gives every widget the app's field style and turns each integer ``*_rial``
field into a ``DisplayMoneyField`` that reads and shows the display unit and
stores integer rial, with the same parser as the invoice and treasury forms.
"""

from __future__ import annotations

from django import forms

from apps.core.form_inputs import FormInputError, parse_form_amount

FIELD_CLASS = "mt-1 w-full min-h-[44px] rounded-field border border-line bg-surface px-3 text-[14px]"
CHECK_CLASS = "w-5 h-5 mt-1"


def unit_label(unit: str) -> str:
    return "ریال" if unit == "rial" else "تومان"


class DisplayMoneyField(forms.CharField):
    """Integer rial in the database, the display unit on the screen."""

    def __init__(self, *, unit: str, **kwargs):
        self.unit = unit or "toman"
        kwargs.setdefault("widget", forms.TextInput(attrs={"inputmode": "decimal", "dir": "ltr"}))
        super().__init__(**kwargs)

    def prepare_value(self, value):
        if value in (None, ""):
            return value
        if isinstance(value, int):
            from apps.commerce.previews import amount_input_text

            return amount_input_text(value, self.unit)
        return value

    def to_python(self, value):
        text = super().to_python(value)
        try:
            return parse_form_amount(text, self.unit, label=str(self.label or "مبلغ"))
        except FormInputError as exc:
            raise forms.ValidationError(str(exc)) from exc


class HesabbModelForm(forms.ModelForm):
    """Pass ``unit=business.display_currency`` when building the form."""

    def __init__(self, *args, unit: str = "toman", **kwargs):
        super().__init__(*args, **kwargs)
        self.unit = unit or "toman"
        for name, field in list(self.fields.items()):
            if name.endswith("_rial") and isinstance(field, forms.IntegerField):
                label = str(field.label or "").replace(" (ریال)", "").replace("(ریال)", "").strip()
                money = DisplayMoneyField(
                    unit=self.unit, label=f"{label} ({unit_label(self.unit)})",
                    required=field.required, help_text=field.help_text,
                )
                money.min_value = field.min_value
                self.fields[name] = money
                field = money
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", CHECK_CLASS)
            elif not isinstance(widget, (forms.RadioSelect, forms.CheckboxSelectMultiple, forms.HiddenInput)):
                widget.attrs["class"] = (widget.attrs.get("class", "") + " " + FIELD_CLASS).strip()

    def clean(self):
        data = super().clean()
        for name, field in self.fields.items():
            if isinstance(field, DisplayMoneyField) and isinstance(data.get(name), int) and data[name] < 0:
                self.add_error(name, f"{field.label} نمی‌تواند منفی باشد.")
        return data

"""Shared building blocks for list pages (Phase 5c): cards on phones, a table on desktop.

Views turn their rows into plain dicts here, so templates only lay them out and every
number, date and amount is formatted on the server.
"""

from __future__ import annotations

import datetime
from typing import Any
from urllib.parse import urlencode

from apps.core.types import format_jalali, format_money, to_persian_digits

_FA_SEPARATORS = str.maketrans({",": "٬", ".": "٫"})

STATUS_LABELS = {"posted": "قطعی", "draft": "پیش‌نویس", "reversed": "حذف‌شده"}


def fa_date(value: datetime.date | datetime.datetime | None) -> str:
    return format_jalali(value, persian_digits=True) if value else "—"


def fa_money(rials: int | None, unit: str) -> str:
    if rials is None:
        return "—"
    return format_money(int(rials), display_unit=unit, persian_digits=True).translate(_FA_SEPARATORS)


def fa_number(value: Any) -> str:
    return to_persian_digits(str(value)) if value not in (None, "") else "—"


def status_badge(status: str, label: str | None = None) -> tuple[str, str]:
    return (status, label or STATUS_LABELS.get(status, status))


def section(section_id: str) -> dict[str, Any]:
    from apps.core.navigation import NAV_SECTIONS

    return next(sec for sec in NAV_SECTIONS if sec["id"] == section_id)


def chips(base_url: str, param: str, options: list[tuple[str, str]], current: str, keep: dict | None = None) -> list[dict]:
    """Filter chips: [(value, label)]; value "" means «همه»."""
    out = []
    for value, label in options:
        query = {k: v for k, v in (keep or {}).items() if v}
        if value:
            query[param] = value
        out.append({"label": label, "url": base_url + ("?" + urlencode(query) if query else ""), "active": value == current})
    return out


_AUDIT_SUBJECTS = {
    "journal": "سند حسابداری",
    "invoice": "فاکتور",
    "cash_tx": "سند دریافت و پرداخت",
    "party_adjustment": "اصلاح حساب شخص",
    "opening_balance": "اطلاعات اول دوره",
    "stock_count": "انبارگردانی",
    "stock_transfer": "انتقال بین انبارها",
    "warehouse": "انبار",
    "party": "شخص",
    "item_policy": "فروش بیش از موجودی کالا",
    "item": "کالا",
    "financial_account_policy": "پرداخت بیش از مانده",
    "financial_account": "بانک یا صندوق",
    "account": "حساب",
    "fiscal_year": "سال مالی",
    "setting": "تنظیمات",
    "import_batch": "ورود اطلاعات از اکسل",
    "import_duplicate_hash": "ورود اطلاعات تکراری",
    "allocation": "تسویه",
    "cheque": "چک",
    "cash_count": "شمارش صندوق",
    "coa": "جدول حساب‌ها",
    "full_export": "پشتیبان‌گیری",
    "report": "گزارش",
    "sessions": "نشست‌های کاربر",
    "business_switch": "تغییر کسب‌وکار",
    "permission": "دسترسی",
}
_AUDIT_ACTIONS = {
    "posted": "ثبت قطعی",
    "reversed": "حذف شد",
    "created": "ایجاد شد",
    "updated": "ویرایش شد",
    "changed": "تغییر کرد",
    "closed": "بسته شد",
    "reopened": "دوباره باز شد",
    "deactivated": "غیرفعال شد",
    "released": "لغو شد",
    "staged": "آماده شد",
    "committed": "ثبت شد",
    "exported": "خروجی گرفته شد",
    "seeded": "ساخته شد",
    "revoked": "لغو شد",
    "denied": "رد شد",
    "conflict": "تکراری بود",
}
_AUDIT_EXACT = {"login": "ورود به برنامه", "logout": "خروج از برنامه", "login_locked": "قفل ورود"}


def audit_event_label(event_type: str) -> str:
    """Persian title for an audit event code; unknown codes are shown as they are."""
    if event_type in _AUDIT_EXACT:
        return _AUDIT_EXACT[event_type]
    code = event_type
    rejected = False
    for suffix in ("_rejected",):
        if code.endswith(suffix):
            code, rejected = code[: -len(suffix)], True
    for subject in sorted(_AUDIT_SUBJECTS, key=len, reverse=True):
        if code == subject or code.startswith(subject + "_"):
            rest = code[len(subject) + 1:]
            action = _AUDIT_ACTIONS.get(rest.split("_")[-1], "") if rest else ""
            label = _AUDIT_SUBJECTS[subject] + (f": {action}" if action and not rejected else "")
            return label + (" — رد شد" if rejected else "")
    return event_type

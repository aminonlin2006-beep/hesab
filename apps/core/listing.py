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


def persian_letters_expr(field: str):
    """ORDER BY expression for a name field with Arabic Yeh/Kaf normalised
    to Persian Yeh/Kaf (PostgreSQL translate).

    The databases here use C.UTF-8 collation (byte order), so a plain
    ORDER BY name is NOT Persian alphabetical order: Arabic ي/ك sort far
    from Persian ی/ک. This fixes that split only; full Persian collation
    needs a fa_IR database collation (verify on staging before relying on
    it — see the list-print fix notes)."""
    from django.db.models import F, Func, Value

    return Func(F(field), Value("\u064a\u0643"), Value("\u06cc\u06a9"), function="translate")


def persian_search_expr(field: str):
    """Database expression matching normalize_search_text (B-03).

    PostgreSQL translate(): characters in the FROM string beyond the
    length of TO are deleted, so ZWNJ/ZWJ/tatweel/space vanish and the
    rest fold exactly like the Python normaliser. Lower-casing for Latin
    text is left to icontains on the annotated value.
    """
    from django.db.models import F, Func, Value

    from_chars = "يكىةؤإأ" + "۰۱۲۳۴۵۶۷۸۹" + "٠١٢٣٤٥٦٧٨٩" + "\u200c\u200d\u0640 \t"
    to_chars = "یکیهو" + "اا" + "0123456789" + "0123456789"
    return Func(F(field), Value(from_chars), Value(to_chars), function="translate")


def parse_sort(request, allowed: dict[str, tuple], default: str) -> tuple[str, tuple]:
    """Pick the ?sort= value for a list page.

    ``allowed`` maps a sort key to ``(label, order_by_tuple)``; an unknown
    or empty value falls back to ``default`` silently and never raises on
    bad input (method rule 7: shared helpers degrade gracefully)."""
    raw = (request.GET.get("sort") or "").strip()
    key = raw if raw in allowed else default
    return key, allowed[key]


def account_number_norm_expr(field: str = "account_number"):
    """A database expression for an account number normalised to ASCII
    digits (PostgreSQL translate). Review 2: numbers saved before digit
    normalisation may hold Persian/Arabic digits, even mixed with ASCII —
    matching the query in both digit forms cannot match those. Normalising
    the stored value during comparison matches every mixture, and the
    caller keeps the four-digit-ending restriction for users without
    view_profit_cost on the normalised value."""
    from django.db.models import F, Func, Value

    from apps.core.types import ARABIC_DIGITS, ASCII_DIGITS, PERSIAN_DIGITS

    return Func(
        F(field),
        Value(PERSIAN_DIGITS + ARABIC_DIGITS),
        Value(ASCII_DIGITS + ASCII_DIGITS),
        function="translate",
    )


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
    "public_link": "لینک عمومی",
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
_AUDIT_EXACT = {"auto_settle_failed": "تسویهٔ خودکار انجام نشد", "login": "ورود به برنامه", "logout": "خروج از برنامه", "login_locked": "قفل ورود"}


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


def paginate_list(request, object_list, per_page: int = 50, page_param: str = "page") -> tuple[Any, dict[str, Any]]:
    """Paginate any queryset or sequence (50/page) while keeping existing GET filters.

    Print mode (?print=1): one page with every filtered row. The report
    print button links to ?print=1, and the printed rows must match the
    totals, which always cover the full filtered set — a paginated print
    would silently drop rows (CodeRabbit review 1 on PR #5, Major).
    """
    from django.core.paginator import Paginator

    if request.GET.get("print") == "1":
        try:
            total = object_list.count()
        except TypeError:
            # Plain sequences (list.count needs an argument).
            total = len(object_list)
        per_page = max(total, 1)

    paginator = Paginator(object_list, per_page)
    page_obj = paginator.get_page(request.GET.get(page_param))
    params = request.GET.copy()
    params.pop(page_param, None)
    base_query = params.urlencode()
    page_range = (
        list(paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1))
        if paginator.num_pages > 1
        else []
    )
    pagination = {
        "page_obj": page_obj,
        "base_query": base_query,
        "page_param": page_param,
        "page_range": page_range,
        "ellipsis": paginator.ELLIPSIS,
        "total_count": paginator.count,
        "start_index": page_obj.start_index() if paginator.count else 0,
        "end_index": page_obj.end_index() if paginator.count else 0,
        "num_pages": paginator.num_pages,
    }
    return page_obj, pagination

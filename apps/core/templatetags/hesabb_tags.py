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
    import datetime as _dt

    if isinstance(value, _dt.date):
        # datetime is a subclass of date; format_jalali handles both.
        return format_jalali(value, persian_digits=True)
    import jdatetime as _jd

    if isinstance(value, _jd.date):
        return format_jalali(value.togregorian(), persian_digits=True)
    if isinstance(value, str):
        # A Jalali date string ("1405/09/01", Persian digits allowed) is
        # already Jalali: validate it and format it back with Persian
        # digits. Anything else (e.g. "Nov. 22, 2026", the string that
        # {% firstof %} used to produce) is not a date: show "—", never
        # raise in a template filter — same rule as fa_jalali_datetime.
        from apps.core.types import jalali_to_gregorian

        try:
            return format_jalali(jalali_to_gregorian(value), persian_digits=True)
        except (ValueError, TypeError):
            return "—"
    return "—"


_FA_SEPARATORS = str.maketrans({",": "٬", ".": "٫"})


@register.filter
def fa_amount(rials, unit: str = "toman") -> str:
    """Return only the displayed amount, without the currency label."""
    if rials is None:
        return "—"
    formatted = format_money(int(rials), display_unit=unit or "toman", persian_digits=True)
    if " (" in formatted:  # not a whole toman: «۹۹۱٬۶۶۷ (۹٬۹۱۶٬۶۶۷ ریال)»
        main, exact = formatted.split(" (", 1)
        return f"{main.rsplit(' ', 1)[0]} ({exact}".translate(_FA_SEPARATORS)
    return formatted.rsplit(" ", 1)[0].translate(_FA_SEPARATORS)


@register.filter
def money_input(rials, unit: str = "toman") -> str:
    """Rial -> text for an amount input in the display unit (same as the invoice form)."""
    if rials in (None, ""):
        return ""
    from apps.commerce.previews import amount_input_text

    try:
        return amount_input_text(int(rials), unit or "toman")
    except (TypeError, ValueError):
        return ""


@register.filter
def fa_amount_main(rials, unit: str = "toman") -> str:
    """The big number only (whole toman when the amount is not a whole toman)."""
    text = fa_amount(rials, unit)
    return text.split(" (", 1)[0]


@register.filter
def fa_rial_exact(rials, unit: str = "toman") -> str:
    """«۹٬۹۱۶٬۶۶۷ ریال» when a toman amount is not whole, else "" (owner decision 2026-12-13)."""
    if rials is None or (unit or "toman") != "toman" or int(rials) % 10 == 0:
        return ""
    return format_money(int(rials), display_unit="rial", persian_digits=True).translate(_FA_SEPARATORS)


@register.filter
def fa_money(rials, unit: str = "toman") -> str:
    if rials is None:
        return "—"
    return format_money(int(rials), display_unit=unit, persian_digits=True).translate(_FA_SEPARATORS)


@register.simple_tag
def journal_trail(entry) -> list[dict]:
    """Accounting trail of a document: its journal entry plus any reversal entries.

    Returns [{"label": "سند ۱۲", "role": "اصلی"|"حذف", "id": pk}] in posting order.
    Shown only to users who can open journal entries (view_profit_cost).
    """
    if not entry or not getattr(entry, "pk", None):
        return []
    from apps.ledger.models import JournalEntry

    rows = [{"label": f"سند {to_persian_digits(entry.number or '—')}", "role": "", "id": entry.pk}]
    for rev in JournalEntry.objects.filter(reversed_entry=entry).order_by("id"):
        rows.append(
            {"label": f"سند {to_persian_digits(rev.number or '—')}", "role": "حذف", "id": rev.pk}
        )
    return rows


def _safe_local_path(value: str) -> str:
    """Only same-site relative paths ("/x?y") are accepted as a return address."""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 1500:
        return ""
    return value


@register.simple_tag(takes_context=True)
def back_param(context) -> str:
    """Query fragment that carries the current page (with its filters) as the return address."""
    from urllib.parse import quote

    request = context.get("request")
    if request is None:
        return ""
    return "back=" + quote(request.get_full_path(), safe="")


@register.simple_tag(takes_context=True)
def back_or(context, default="") -> str:
    """Return address from ?back= (e.g. the report the user came from), else the page's default."""
    request = context.get("request")
    if request is not None:
        back = _safe_local_path(request.GET.get("back", ""))
        if back:
            return back
    return default or ""


@register.filter
def doc_url(source_type, source_id=None) -> str:
    """{{ row.doc_type|doc_url:row.doc_id }} → detail page of the document ("" if none)."""
    from apps.core.doclinks import doc_url as _doc_url

    return _doc_url(source_type, source_id)


@register.filter
def doc_title(source_type, source_id=None) -> str:
    """Kind + number + person of a report row's document (batch 3)."""
    from apps.core.doclinks import doc_title as _doc_title

    return _doc_title(source_type, source_id)


@register.filter
def doc_kind(source_type) -> str:
    """Readable document kind for a source_type (e.g. "cash_tx_receipt" → "دریافت و پرداخت")."""
    from apps.core.doclinks import doc_kind_label

    return doc_kind_label(source_type)


@register.simple_tag(takes_context=True)
def with_back(context, url) -> str:
    """Append the current page as ?back= so the detail page's back arrow returns here."""
    if not url:
        return ""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{back_param(context)}"


@register.simple_tag(takes_context=True)
def party_statement_url(context, party_id) -> str:
    """Statement of one person, keeping the report's year and period."""
    from urllib.parse import urlencode

    from django.urls import reverse

    request = context.get("request")
    params = {"section": "statement", "party_id": party_id}
    if request is not None:
        for key in ("fiscal_year", "date_from", "date_to"):
            if request.GET.get(key):
                params[key] = request.GET[key]
    return reverse("reporting:parties") + "?" + urlencode(params)


@register.simple_tag(takes_context=True)
def account_turnover_url(context, code) -> str:
    """General ledger of a subsidiary account by its code, keeping the report's year and period."""
    from urllib.parse import urlencode

    from django.urls import reverse

    from apps.ledger.models import Account

    business = context.get("business")
    request = context.get("request")
    if business is None or not code:
        return ""
    cache = context.render_context.setdefault("_acc_by_code", {})
    if not cache:
        cache.update(
            dict(
                Account.objects.filter(business=business, level=Account.LEVEL_SUBSIDIARY).values_list("code", "id")
            )
        )
    acc_id = cache.get(str(code))
    if not acc_id:
        return ""
    params = {"account_id": acc_id}
    if request is not None:
        for key in ("fiscal_year", "date_from", "date_to"):
            if request.GET.get(key):
                params[key] = request.GET[key]
    return reverse("ledger:report_turnover") + "?" + urlencode(params)


@register.simple_tag(takes_context=True)
def statement_mode_url(context, detail) -> str:
    """Same statement page, switched between «خلاصه» (0) and «با ریز اقلام» (1)."""
    from urllib.parse import urlencode

    request = context.get("request")
    params = {k: v for k, v in request.GET.items() if k not in ("detail", "export")} if request else {}
    if str(detail) == "1":
        params["detail"] = "1"
    return "?" + urlencode(params)


@register.simple_tag(takes_context=True)
def statement_print_url(context, party_id) -> str:
    """A4 print of the statement with the same year, period and mode."""
    from urllib.parse import urlencode

    from django.urls import reverse

    request = context.get("request")
    params = {}
    if request is not None:
        for key in ("fiscal_year", "date_from", "date_to", "detail"):
            if request.GET.get(key):
                params[key] = request.GET[key]
    url = reverse("reporting:party_statement_print", args=[party_id])
    return url + ("?" + urlencode(params) if params else "")


@register.filter
def split_csv(value) -> list[str]:
    """"a,b,c" → ["a", "b", "c"] (fixed option lists in templates)."""
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


@register.simple_tag(takes_context=True)
def attachments_list(context, doc_type, doc_id) -> list:
    """Batch 4: [{id, name, is_image}] attached to a document of the active business."""
    from apps.core.attachments import attachments_for, is_image

    business = context.get("active_business")
    return [
        {"id": a.pk, "name": a.original_name or "پیوست", "is_image": is_image(a)}
        for a in attachments_for(business, doc_type, doc_id)
    ]


@register.filter
def fa_jalali_datetime(value) -> str:
    """Jalali date + HH:MM in Asia/Tehran timezone with Persian digits."""
    if value is None:
        return "—"
    import datetime as _dt
    from apps.core.types import TEHRAN_TZ

    if isinstance(value, _dt.datetime):
        dt = value.astimezone(TEHRAN_TZ) if value.tzinfo is not None else value
        date_part = format_jalali(dt, persian_digits=True)
        time_part = to_persian_digits(f"{dt.hour:02d}:{dt.minute:02d}")
        return f"{date_part} {time_part}"
    if isinstance(value, _dt.date):
        return format_jalali(value, persian_digits=True)
    # Ledger reports (journal, trial balance) have no generated_at key, so the
    # template passes '' here; never let a non-date value raise in the filter.
    return "—"


@register.filter
def has_any_badge(records) -> bool:
    """True if at least one record dict in the list carries a non-empty badge."""
    return any(bool(r.get("badge")) for r in (records or []))

"""One place that turns a document reference (source_type, id) into its detail page.

Used by reports so that every row opens the document behind it (section 12, item 1).
Reversal references ("…_reversal") open the original document, which shows both.
"""

from __future__ import annotations

from django.urls import NoReverseMatch, reverse

_LABELS = (
    ("invoice", "فاکتور"),
    ("return_credit", "برگشت"),
    ("cash_tx", "دریافت و پرداخت"),
    ("party_adjustment", "اصلاح حساب"),
    ("stock_count", "انبارگردانی"),
    ("opening", "اول دوره"),
    ("journal_entry", "سند حسابداری"),
    ("fiscal_year", "بستن سال"),
)


def _route(source_type: str, source_id) -> tuple[str, list]:
    st = (source_type or "").strip()
    sid = int(source_id) if str(source_id or "").isdigit() else None
    if st.startswith("invoice") or st == "return_credit":
        return ("commerce:invoice_detail", [sid]) if sid else ("", [])
    if st.startswith("cash_tx") or st in ("accrued_expense", "refund"):
        return ("treasury:tx_detail", [sid]) if sid else ("", [])
    if st.startswith("party_adjustment"):
        return ("treasury:party_adjustment_detail", [sid]) if sid else ("", [])
    if st.startswith("stock_count"):
        return ("inventory:stock_count_detail", [sid]) if sid else ("", [])
    if st.startswith("journal_entry"):
        return ("ledger:entry_detail", [sid]) if sid else ("", [])
    if st.startswith("opening"):
        return ("treasury:opening_balance", [])
    if st.startswith("fiscal_year"):
        return ("ledger:fiscal_years", [])
    return ("", [])


def doc_url(source_type: str, source_id=None) -> str:
    name, args = _route(source_type, source_id)
    if not name:
        return ""
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return ""


def doc_kind_label(source_type: str) -> str:
    st = (source_type or "").strip()
    for prefix, label in _LABELS:
        if st.startswith(prefix):
            return ("معکوس " + label) if st.endswith("_reversal") else label
    return ""

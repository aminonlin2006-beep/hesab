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
    ("cheque", "چک"),
    ("cash_count", "شمارش صندوق"),
    ("stock_count", "انبارگردانی"),
    ("stock_transfer", "انتقال بین انبارها"),
    ("opening", "اول دوره"),
    ("journal_entry", "سند حسابداری"),
    ("fiscal_year", "بستن سال"),
)


# Documents added by modules (apps.core.modules.register_module → doc_types).
_MODULE_DOC_TYPES: list[tuple[str, str, str]] = []


def register_doc_type(prefix: str, label: str, url_name: str) -> None:
    """A module's document: reports name it and link to url_name(args=[id])."""
    if all(p != prefix for p, _l, _u in _MODULE_DOC_TYPES):
        _MODULE_DOC_TYPES.append((prefix, label, url_name))


def _route(source_type: str, source_id) -> tuple[str, list]:
    st = (source_type or "").strip()
    sid = int(source_id) if str(source_id or "").isdigit() else None
    for prefix, _label, url_name in _MODULE_DOC_TYPES:
        if st.startswith(prefix):
            return (url_name, [sid]) if sid else ("", [])
    if st.startswith("invoice") or st == "return_credit":
        return ("commerce:invoice_detail", [sid]) if sid else ("", [])
    if st.startswith("cash_tx") or st in ("accrued_expense", "refund"):
        return ("treasury:tx_detail", [sid]) if sid else ("", [])
    if st.startswith("party_adjustment"):
        return ("treasury:party_adjustment_detail", [sid]) if sid else ("", [])
    if st.startswith("cheque_event") and sid:
        from apps.treasury.models import ChequeEvent

        cheque_id = ChequeEvent.objects.filter(pk=sid).values_list("cheque_id", flat=True).first()
        return ("treasury:cheque_detail", [cheque_id]) if cheque_id else ("", [])
    if st.startswith("cheque") or st in ("cheque_in", "cheque_out"):
        return ("treasury:cheque_detail", [sid]) if sid else ("", [])
    if st.startswith("cash_count"):
        return ("treasury:cash_count_list", [])
    if st.startswith("stock_count"):
        return ("inventory:stock_count_detail", [sid]) if sid else ("", [])
    if st.startswith("stock_transfer"):
        return ("inventory:transfer_detail", [sid]) if sid else ("", [])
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
    for prefix, label in (*((p, lab) for p, lab, _u in _MODULE_DOC_TYPES), *_LABELS):
        if st.startswith(prefix):
            return ("حذفِ " + label) if st.endswith("_reversal") else label
    return ""


def _describe(source_type: str, sid: int) -> tuple[str, object, str] | None:
    """(specific label, number, party name) of a core document, or None."""
    st = source_type
    if st.startswith("invoice") or st == "return_credit":
        from apps.commerce.models import Invoice

        doc = Invoice.objects.select_related("party").filter(pk=sid).first()
        return (doc.get_invoice_type_display(), doc.number, doc.party.name if doc.party_id else "") if doc else None
    if st.startswith("cash_tx") or st in ("accrued_expense", "refund"):
        from apps.treasury.models import CashTransaction

        doc = CashTransaction.objects.select_related("party").filter(pk=sid).first()
        return (doc.get_tx_type_display(), doc.number, doc.party.name if doc.party_id else "") if doc else None
    if st.startswith("party_adjustment"):
        from apps.treasury.models import PartyAdjustment

        doc = PartyAdjustment.objects.select_related("party").filter(pk=sid).first()
        return ("اصلاح حساب", doc.number, doc.party.name if doc.party_id else "") if doc else None
    if st.startswith("cheque"):
        from apps.core.types import to_persian_digits as _fa
        from apps.treasury.models import Cheque, ChequeEvent

        if st.startswith("cheque_event"):
            ev = ChequeEvent.objects.select_related("cheque__party").filter(pk=sid).first()
            if ev is None:
                return None
            ch = ev.cheque
            return (f"{ev.get_event_type_display()} {_fa(ch.serial)}", None, ch.party.name)
        ch = Cheque.objects.select_related("party").filter(pk=sid).first()
        return (f"{ch.get_kind_display()} {_fa(ch.serial)}", None, ch.party.name) if ch else None
    if st.startswith("stock_transfer"):
        from apps.inventory.models import StockTransfer

        tr = StockTransfer.objects.select_related("from_warehouse", "to_warehouse").filter(pk=sid).first()
        return ("انتقال کالا", tr.number, f"{tr.from_warehouse.name} ← {tr.to_warehouse.name}") if tr else None
    return None


def doc_title(source_type: str, source_id=None) -> str:
    """«فاکتور فروش ۱۲ — علی رضایی»: kind, number and person of the row's document."""
    from apps.core.types import to_persian_digits

    st = (source_type or "").strip()
    sid = int(source_id) if str(source_id or "").isdigit() else None
    info = _describe(st, sid) if sid else None
    if not info:
        return doc_kind_label(st)
    label, number, party = info
    text = f"{label} {to_persian_digits(number)}" if number else label
    if st.endswith("_reversal"):
        text = "حذفِ " + text
    return f"{text} — {party}" if party else text

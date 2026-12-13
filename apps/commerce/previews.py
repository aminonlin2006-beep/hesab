"""Read-only previews for the invoice form (Phase 5b): line amounts, totals, party balance.

Nothing here writes to the database. Totals come from the existing
preflight_invoice service so the browser never calculates money.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Sum

from apps.commerce.models import Invoice, Party
from apps.commerce.services import InvoiceLineInput, preflight_invoice
from apps.core.form_inputs import (
    FormInputError,
    form_error_message,
    parse_form_amount,
    parse_form_date,
    parse_form_id,
    parse_form_qty,
    row_prefix,
)
from apps.core.types import amount_in_words, format_money, multiply_qty_price_rial

_FA_SEPARATORS = str.maketrans({",": "٬", ".": "٫"})


def money_text(rials: int, unit: str) -> str:
    return format_money(int(rials), display_unit=unit, persian_digits=True).translate(_FA_SEPARATORS)


def party_ledger_balance(business, party_id: int) -> int:
    """Current balance of a party on 1104 + 2101 (debit − credit), all finalized entries except P-20.

    Positive = the party owes the business (بدهکار), negative = the business owes the party (بستانکار).
    Same scope as invariant 4 of check_integrity.
    """
    from apps.ledger.models import Account, JournalEntry, JournalLine

    totals = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
            account__code__in=("1104", "2101"),
            dimension_type=Account.DIM_PARTY,
            dimension_id=party_id,
        )
        .exclude(journal_entry__rule_code="P-20")
        .aggregate(d=Sum("debit"), c=Sum("credit"))
    )
    return int(totals["d"] or 0) - int(totals["c"] or 0)


def invoice_party_balances(inv) -> dict | None:
    """Person's balance right before and right after this invoice (printed under the invoice, batch 3).

    «After» includes the invoice's own entries and a same-day receipt settled on it (cash sale);
    later documents are ignored, so a reprint next month still shows the figures of that day.
    """
    from django.db.models import Q

    from apps.ledger.models import Account, JournalEntry, JournalLine
    from apps.treasury.models import Allocation

    if inv.status != Invoice.STATUS_POSTED or not inv.party_id or getattr(inv.party, "is_system", False):
        return None
    own = set(
        JournalEntry.objects.filter(business_id=inv.business_id, source_id=inv.id, source_type__startswith="invoice")
        .exclude(source_type__endswith="_reversal")
        .values_list("id", flat=True)
    )
    if not own:
        return None
    cash_ids = list(
        Allocation.objects.filter(
            business_id=inv.business_id,
            target_type=Allocation.TARGET_INVOICE,
            target_id=inv.id,
            source_type=Allocation.SOURCE_CASH_TX,
            status=Allocation.STATUS_ACTIVE,
        ).values_list("source_id", flat=True)
    )
    if cash_ids:
        own |= set(
            JournalEntry.objects.filter(
                business_id=inv.business_id, source_type="cash_tx", source_id__in=cash_ids,
                effective_date=inv.effective_date,
            ).values_list("id", flat=True)
        )
    lines = JournalLine.objects.filter(
        journal_entry__business_id=inv.business_id,
        journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
        account__code__in=("1104", "2101"),
        dimension_type=Account.DIM_PARTY,
        dimension_id=inv.party_id,
    ).exclude(journal_entry__rule_code="P-20")

    def total(qs) -> int:
        agg = qs.aggregate(d=Sum("debit"), c=Sum("credit"))
        return int(agg["d"] or 0) - int(agg["c"] or 0)

    day = inv.effective_date
    before = total(
        lines.filter(Q(journal_entry__effective_date__lt=day) | Q(journal_entry__effective_date=day, journal_entry_id__lt=min(own)))
        .exclude(journal_entry_id__in=own)
    )
    after = before + total(lines.filter(journal_entry_id__in=own))

    def side(v: int) -> str:
        return "بدهکار" if v > 0 else "بستانکار" if v < 0 else "تسویه"

    return {"before": abs(before), "before_side": side(before), "after": abs(after), "after_side": side(after)}


def party_balances(business, party_ids) -> dict[int, int]:
    """party_ledger_balance for many parties in one query."""
    from apps.ledger.models import Account, JournalEntry, JournalLine

    rows = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
            account__code__in=("1104", "2101"),
            dimension_type=Account.DIM_PARTY,
            dimension_id__in=list(party_ids),
        )
        .exclude(journal_entry__rule_code="P-20")
        .values("dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )
    return {row["dimension_id"]: int(row["d"] or 0) - int(row["c"] or 0) for row in rows}


def balance_text(balance: int, unit: str) -> str:
    if balance == 0:
        return "تسویه"
    return f"{money_text(abs(balance), unit)} {'بدهکار' if balance > 0 else 'بستانکار'}"


def party_balance_text(business, party_id: int, unit: str) -> str:
    balance = party_ledger_balance(business, party_id)
    if balance == 0:
        return "مانده: تسویه"
    side = "بدهکار" if balance > 0 else "بستانکار"
    return f"مانده: {money_text(abs(balance), unit)} {side}"


def invoice_form_preview(*, business, post, rows: list[dict[str, str]], unit: str) -> dict[str, Any]:
    """Per-row net amounts and server totals for the half-filled invoice form."""
    result: dict[str, Any] = {"lines": [], "errors": [], "party_balance": "", "totals": None}
    line_inputs: list[InvoiceLineInput] = []
    subtotal = 0
    for idx, row in enumerate(rows, start=1):
        entry = {"net": "", "error": ""}
        if row["item"] or row["expense"]:
            try:
                qty = parse_form_qty(row["qty"], row=idx)
                price = parse_form_amount(row["price"], unit, label="قیمت واحد", row=idx)
                discount = parse_form_amount(row["discount"], unit, label="تخفیف ردیف", row=idx)
                net = multiply_qty_price_rial(qty, price) - discount
                entry["net"] = money_text(net, unit)
                subtotal += net
                line_inputs.append(
                    InvoiceLineInput(
                        item=parse_form_id(row["item"], missing_message=f"{row_prefix(idx)}کالا نامعتبر است.") if row["item"] else None,
                        expense_account=row["expense"] or None,
                        qty_milli=qty,
                        unit_price_rial=price,
                        line_discount_rial=discount,
                        unit_name=row.get("unit", "").strip() if row["item"] else "",
                    )
                )
            except (FormInputError, ValueError, TypeError) as exc:
                entry["error"] = form_error_message(exc)
        result["lines"].append(entry)

    party_id = None
    raw_party = (post.get("party_id") or "").strip()
    if raw_party.isdigit() and Party.objects.filter(business=business, pk=int(raw_party)).exists():
        party_id = int(raw_party)
        result["party_balance"] = party_balance_text(business, party_id, unit)

    try:
        inv_disc = parse_form_amount(post.get("invoice_discount"), unit, label="تخفیف کل فاکتور")
        direct_cost = parse_form_amount(post.get("direct_cost"), unit, label="هزینهٔ مستقیم خرید")
    except FormInputError as exc:
        result["errors"].append(form_error_message(exc))
        return result

    totals: dict[str, Any] = {
        "subtotal": money_text(subtotal, unit),
        "invoice_discount": money_text(inv_disc, unit) if inv_disc else "",
        "direct_cost": money_text(direct_cost, unit) if direct_cost else "",
        "net_total": "",
        "words": "",
        "hint": "",
    }
    invoice_type = post.get("invoice_type")
    if invoice_type not in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE):
        invoice_type = Invoice.TYPE_SALES
    if party_id is None:
        totals["hint"] = "برای محاسبهٔ مبلغ قابل پرداخت، شخص را انتخاب کنید."
    elif not line_inputs:
        totals["hint"] = "هنوز ردیف کاملی وارد نشده است."
    else:
        try:
            eff_date = parse_form_date(post.get("effective_date_jalali"))
        except FormInputError as exc:
            totals["hint"] = form_error_message(exc)
        else:
            preflight = preflight_invoice(
                business=business,
                invoice_type=invoice_type,
                effective_date=eff_date,
                party=party_id,
                lines=line_inputs,
                invoice_discount_rial=inv_disc,
                direct_cost_rial=direct_cost,
            )
            net_total = (preflight.get("summary") or {}).get("net_total_rial")
            if net_total is None:
                totals["hint"] = "؛ ".join(preflight.get("blocking_errors") or []) or "جمع فاکتور محاسبه نشد."
            else:
                totals["net_total"] = money_text(net_total, unit)
                totals["words"] = amount_in_words(net_total, unit)
            # Show blocking problems (e.g. not enough stock) while typing,
            # not only on the review page.
            row_errors = {ln.get("error") for ln in result["lines"] if ln.get("error")}
            for msg in preflight.get("blocking_errors") or []:
                if msg not in result["errors"] and msg not in row_errors and not msg.startswith("ردیف"):
                    result["errors"].append(msg)
    result["totals"] = totals
    return result



# --------------------------------------------------------------------------- pickers (Fix-23)
PICKER_LIMIT = 20


def amount_input_text(rials: int, unit: str) -> str:
    """Rial amount as text for an amount input in the display unit (Persian digits, ٬ grouping)."""
    rials = int(rials)
    if unit == "toman":
        whole, rem = divmod(rials, 10)
        text = f"{whole:,}" + (f".{rem}" if rem else "")
    else:
        text = f"{rials:,}"
    from apps.core.types import to_persian_digits

    return to_persian_digits(text).translate(_FA_SEPARATORS)


def search_parties(business, query: str, role: str, include_inactive: bool = False) -> dict[str, Any]:
    """Active persons matching name or phone (no roles, section 12-3); walk-in customer only for sales.

    Phase 4: returns the total match count and has_more so the combobox can
    say «…و N مورد دیگر» instead of silently capping at PICKER_LIMIT.

    include_inactive (review 1, Major 7): the report filter picker must see
    the same parties the report context lists (ALL parties in the business);
    document-entry pickers keep the active-only default.
    """
    from django.db.models import Q

    from apps.core.listing import persian_search_expr
    from apps.core.types import normalize_digits, normalize_search_text

    qs = Party.objects.filter(business=business)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    if role == "customer":
        pass  # sales side: everyone, including the walk-in customer
    elif role == "vendor":
        qs = qs.filter(is_system=False)
    else:  # "all": every person (used by «اصلاح حساب اشخاص»); never the walk-in customer
        qs = qs.filter(is_system=False)
    text = (query or "").strip()
    if text:
        digits = normalize_digits(text)
        qs = qs.annotate(_norm_name=persian_search_expr("name")).filter(
            Q(_norm_name__icontains=normalize_search_text(text)) | Q(phone__icontains=digits)
        )
    total = qs.count()
    rows = []
    for party in qs.order_by("-is_system", "name")[:PICKER_LIMIT]:
        rows.append(
            {
                "id": party.id,
                "name": party.name,
                "phone": party.phone,
                "is_customer": party.is_customer,
                "is_vendor": party.is_vendor,
            }
        )
    return {"results": rows, "total": total, "has_more": total > len(rows)}


def item_units(item) -> list[dict[str, str]]:
    """Units offered on an invoice line: the base unit (value "") first, then its conversions (Fix-25)."""
    from apps.core.types import format_qty_milli, to_persian_digits

    units = [{"name": "", "label": item.base_unit}]
    for uc in sorted(item.unit_conversions.all(), key=lambda u: u.unit_name):
        factor = to_persian_digits(format_qty_milli(uc.factor_milli)).translate(_FA_SEPARATORS)
        units.append({"name": uc.unit_name, "label": f"{uc.unit_name} ({factor} {item.base_unit})"})
    return units


def search_items(business, query: str, unit: str, *, for_sale: bool, warehouse_ids: set[int] | None = None) -> dict[str, Any]:
    """Active items matching name, code or barcode; exact code/barcode first.

    Phase 4: returns the total match count and has_more (see search_parties).
    Review 2: warehouse_ids limits the shown stock to the member's allowed
    warehouses (None = no limit) — a report reader must not learn exact
    business-wide quantities from warehouses outside their Kardex.
    """
    from django.db.models import Case, IntegerField, Q, Value, When

    from apps.core.listing import persian_search_expr
    from apps.core.types import format_qty_milli, normalize_digits, normalize_search_text, to_persian_digits
    from apps.inventory.models import Item, StockBalance

    text = (query or "").strip()
    qs = Item.objects.filter(business=business, is_active=True)
    if text:
        code = normalize_digits(text)
        qs = qs.annotate(_norm_name=persian_search_expr("name")).filter(
            Q(_norm_name__icontains=normalize_search_text(text)) | Q(code__icontains=code) | Q(barcode=code)
        ).annotate(
            exact=Case(
                When(Q(code__iexact=code) | Q(barcode=code), then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        ).order_by("exact", "code")
    else:
        qs = qs.order_by("code")
    total = qs.count()
    items = list(qs.prefetch_related("unit_conversions")[:PICKER_LIMIT])
    stock: dict[int, int] = {}
    stock_qs = StockBalance.objects.filter(business=business, item__in=items)
    if warehouse_ids is not None:
        stock_qs = stock_qs.filter(warehouse_id__in=warehouse_ids)
    for bal in stock_qs:
        stock[bal.item_id] = stock.get(bal.item_id, 0) + bal.qty_milli
    rows = []
    for it in items:
        goods = it.item_type == Item.TYPE_GOODS
        rows.append(
            {
                "id": it.id,
                "name": it.name,
                "code": to_persian_digits(it.code),
                "unit": it.base_unit,
                "stock": (format_qty_milli(stock.get(it.id, 0)).translate(_FA_SEPARATORS) + " " + it.base_unit)
                if goods
                else "خدمت",
                "price": amount_input_text(it.default_sale_price, unit) if for_sale and it.default_sale_price else (amount_input_text(it.default_purchase_price, unit) if not for_sale and it.default_purchase_price else ""),
                "units": item_units(it),
            }
        )
    return {"results": rows, "total": total, "has_more": total > len(rows)}


def invoice_share_text(inv, unit: str) -> str:
    """Batch 4: plain text of an invoice for the phone's share sheet (WhatsApp, Bale, SMS…)."""
    from apps.core.listing import fa_money
    from apps.core.types import format_jalali, format_qty_milli, to_persian_digits

    kind = "پیش‌فاکتور" if inv.status == Invoice.STATUS_DRAFT else inv.get_invoice_type_display()
    head = f"{kind} {to_persian_digits(inv.number)}" if inv.number else kind
    rows = [f"{inv.business.name}", head, f"تاریخ: {format_jalali(inv.effective_date, persian_digits=True)}"]
    if inv.party_id and not getattr(inv.party, "is_system", False):
        rows.append(f"برای: {inv.party.name}")
    for ln in inv.lines.select_related("item", "expense_account").order_by("line_no", "id"):
        name = ln.item.name if ln.item_id else (ln.expense_account.name if ln.expense_account_id else "")
        unit_name = ln.display_unit if ln.item_id else ""
        qty = to_persian_digits(format_qty_milli(ln.display_qty_milli, persian_digits=False))
        extra = f" ({ln.description})" if ln.description else ""
        rows.append(f"• {name}{extra}: {qty} {unit_name} = {fa_money(ln.net_amount_rial, unit)}")
    rows.append(f"مبلغ قابل پرداخت: {fa_money(inv.net_total_rial, unit)}")
    balances = invoice_party_balances(inv)
    if balances:
        rows.append(f"ماندهٔ حساب: {fa_money(balances['after'], unit)} ({balances['after_side']})")
    if inv.description:
        rows.append(inv.description)
    return "\n".join(rows)


def party_balance_share_text(business, party, unit: str) -> str:
    """Batch 4: «ارسال مانده» text for one person."""
    from apps.core.listing import fa_money

    bal = party_ledger_balance(business, party.id)
    side = "بدهکار" if bal > 0 else "بستانکار" if bal < 0 else "تسویه"
    return f"{business.name}\n{party.name} عزیز، ماندهٔ حساب شما: {fa_money(abs(bal), unit)} ({side})"

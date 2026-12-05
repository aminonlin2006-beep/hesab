"""Batch 5-C: «ورود سابقهٔ کامل از برنامهٔ دیگر» — one Excel workbook, several sheets, every old
document posted again as a real Hesabb document (invoice, receipt/payment, cheque, expense, transfer).

Flow (same safety as the other imports):
1. stage  – read every sheet, check every row, then *try* posting everything inside a transaction
            that is always rolled back (dry run). Nothing is saved; the first document that the
            accounting rules refuse is reported with its sheet and row.
2. commit – the same posting for real, all-or-nothing.

Amounts are in the business display unit (تومان or ریال). Dates are Jalali (1405/01/15) or a date cell.
Documents are posted in date order (purchases before sales on the same day) so stock and cash
balances build up as they did in the old program.
"""
from __future__ import annotations

import datetime
import hashlib
import io
from dataclasses import dataclass, field
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from apps.core.form_inputs import parse_form_amount, parse_form_qty
from apps.core.models import AuditEvent, Business, User
from apps.core.permissions import PERM_MANUAL_JOURNAL
from apps.core.services import record_audit_event, require_business_permission
from apps.core.types import format_jalali, normalize_digits, to_persian_digits
from apps.reporting.importers import _cell_to_str, _parse_flex_date
from apps.reporting.models import ImportBatch

# sheet key -> (sheet title, [(field, column title, required)])
SHEETS: dict[str, tuple[str, list[tuple[str, str, bool]]]] = {
    "accounts": ("صندوق و بانک", [("name", "نام", True), ("kind", "نوع", False), ("number", "شماره حساب", False)]),
    "parties": ("اشخاص", [("name", "نام", True), ("phone", "تلفن", False), ("customer", "مشتری", False),
                          ("vendor", "تأمین‌کننده", False), ("group", "گروه", False)]),
    "items": ("کالاها", [("code", "کد", True), ("name", "نام", True), ("kind", "نوع", False), ("unit", "واحد", False),
                         ("price", "قیمت فروش", False)]),
    "invoices": ("فاکتورها", [("number", "شماره", True), ("kind", "نوع", True), ("date", "تاریخ", True),
                              ("party", "شخص", True), ("item", "کد کالا", False), ("expense", "حساب هزینه", False),
                              ("qty", "تعداد", True), ("unit", "واحد", False), ("price", "فی", True),
                              ("discount", "تخفیف ردیف", False), ("desc", "شرح", False)]),
    "cash": ("دریافت و پرداخت", [("kind", "نوع", True), ("date", "تاریخ", True), ("party", "شخص", True),
                                  ("amount", "مبلغ", True), ("method", "روش", False), ("box", "صندوق یا بانک", True),
                                  ("invoice", "بابت فاکتور", False), ("desc", "شرح", False)]),
    "cheques": ("چک‌ها", [("kind", "نوع", True), ("date", "تاریخ", True), ("party", "شخص", True),
                          ("amount", "مبلغ", True), ("serial", "شماره چک", True), ("sayad", "شناسه صیاد", False),
                          ("bank", "بانک", False), ("due", "سررسید", True), ("box", "حساب بانکی", False),
                          ("status", "وضعیت", False), ("status_date", "تاریخ وضعیت", False),
                          ("endorsee", "خرج نزد", False), ("invoice", "بابت فاکتور", False)]),
    "expenses": ("هزینه‌ها", [("date", "تاریخ", True), ("account", "حساب هزینه", True), ("amount", "مبلغ", True),
                              ("box", "صندوق یا بانک", True), ("desc", "شرح", False)]),
    "transfers": ("انتقال وجه", [("date", "تاریخ", True), ("from", "از", True), ("to", "به", True),
                                 ("amount", "مبلغ", True), ("desc", "شرح", False)]),
}
SHEET_ORDER = list(SHEETS)
# Same-day order: purchases first (stock in), then sales, money, cheques, expenses, transfers.
OP_ORDER = {"purchase": 0, "sales": 1, "cash": 2, "cheque": 3, "cheque_status": 4, "expense": 5, "transfer": 6}

YES = {"بله", "آری", "دارد", "1", "true", "yes", "*", "✓"}
INVOICE_KINDS = {"فروش": "sales", "خرید": "purchase", "sales": "sales", "purchase": "purchase"}
CASH_KINDS = {"دریافت": "receipt", "پرداخت": "payment", "receipt": "receipt", "payment": "payment"}
CASH_METHODS = {"": "cash", "نقد": "cash", "نقدی": "cash", "کارت": "pos", "کارتخوان": "pos", "کارت‌خوان": "pos",
                "pos": "pos", "انتقال": "bank_transfer", "انتقال بانکی": "bank_transfer", "حواله": "bank_transfer",
                "کارت به کارت": "bank_transfer", "واریز": "bank_transfer"}
CHEQUE_KINDS = {"دریافتی": "received", "پرداختی": "issued", "received": "received", "issued": "issued"}
CHEQUE_STATUS = {"": "", "در جریان": "", "نزد صندوق": "", "صادرشده": "", "صادر شده": "",
                 "وصول": "clear", "وصول‌شده": "clear", "وصول شده": "clear", "پاس": "clear", "پاس‌شده": "clear",
                 "پاس شده": "clear", "برگشتی": "bounce", "برگشت": "bounce", "خرج": "endorse", "خرج‌شده": "endorse",
                 "خرج شده": "endorse", "عودت": "return", "عودت‌شده": "return", "استرداد": "return"}
ACCOUNT_KINDS = {"": "cash", "صندوق": "cash", "بانک": "bank", "حساب بانکی": "bank", "تنخواه": "petty",
                 "تنخواه‌گردان": "petty"}


def _norm(text: str) -> str:
    return " ".join(normalize_digits(text or "").replace("ي", "ی").replace("ك", "ک").split())


def _key(text: str) -> str:
    return _norm(text).replace("‌", "").replace(" ", "").lower()


class DryRunRollback(Exception):
    pass


@dataclass
class Parsed:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


# --------------------------------------------------------------------------- reading
def read_workbook(file_bytes: bytes) -> dict[str, list[tuple[int, dict[str, str]]]]:
    """{sheet key: [(excel row number, {field: text})]} for the known sheets present in the file."""
    try:
        wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 — any broken file gets the same message
        raise ValidationError("فایل اکسل (.xlsx) خوانده نشد. فایل نمونه را دانلود کنید و داده‌ها را در آن بنویسید.") from exc
    by_title = {_key(ws.title): ws for ws in wb.worksheets}
    out: dict[str, list[tuple[int, dict[str, str]]]] = {}
    for key, (title, columns) in SHEETS.items():
        ws = by_title.get(_key(title))
        if ws is None:
            continue
        raw = list(ws.iter_rows(values_only=True))
        if not raw:
            continue
        headers = [_key(_cell_to_str(c)) for c in raw[0]]
        index: dict[str, int] = {}
        for fld, col_title, _req in columns:
            if _key(col_title) in headers:
                index[fld] = headers.index(_key(col_title))
        rows: list[tuple[int, dict[str, str]]] = []
        for n, values in enumerate(raw[1:], start=2):
            cells = {fld: _norm(_cell_to_str(values[i] if i < len(values) else "")) for fld, i in index.items()}
            if any(cells.values()):
                rows.append((n, cells))
        out[key] = rows
    wb.close()
    if not out:
        raise ValidationError("هیچ‌کدام از برگه‌های فایل نمونه (فاکتورها، دریافت و پرداخت، …) در این فایل پیدا نشد.")
    return out


def _where(key: str, n: int) -> str:
    return f"برگهٔ «{SHEETS[key][0]}»، ردیف {to_persian_digits(n)}: "


def parse_rows(business: Business, sheets: dict[str, list[tuple[int, dict[str, str]]]]) -> Parsed:
    """Check every row; amounts → Rial, dates → ISO. Names are resolved later (needs the DB)."""
    unit = business.display_currency
    p = Parsed()
    for key in SHEET_ORDER:
        columns = SHEETS[key][1]
        out: list[dict[str, Any]] = []
        for n, cells in sheets.get(key, []):
            where = _where(key, n)
            row: dict[str, Any] = {"row": n}
            ok = True
            for fld, col_title, required in columns:
                if required and not cells.get(fld):
                    p.errors.append(f"{where}ستون «{col_title}» خالی است.")
                    ok = False
            if not ok:
                continue
            try:
                for fld, val in cells.items():
                    if fld in ("date", "due", "status_date"):
                        row[fld] = _parse_flex_date(val).isoformat() if val else ""
                    elif fld in ("amount", "price", "discount") or (key == "items" and fld == "price"):
                        row[fld] = parse_form_amount(val, unit) if val else 0
                    elif fld == "qty":
                        row[fld] = parse_form_qty(val)
                    else:
                        row[fld] = val
            except (ValueError, ValidationError) as exc:
                msg = exc.messages[0] if isinstance(exc, ValidationError) else str(exc)
                p.errors.append(f"{where}{msg}")
                continue
            if key == "invoices":
                row["kind"] = INVOICE_KINDS.get(row["kind"], "")
                if not row["kind"]:
                    p.errors.append(f"{where}نوع فاکتور باید «فروش» یا «خرید» باشد.")
                    continue
                if not row.get("item") and (row["kind"] == "sales" or not row.get("expense")):
                    p.errors.append(f"{where}«کد کالا» را بنویسید (برای خرید خدمت یا هزینه: «حساب هزینه»).")
                    continue
            elif key == "cash":
                row["kind"] = CASH_KINDS.get(row["kind"], "")
                row["method"] = CASH_METHODS.get(row.get("method", ""), "")
                if not row["kind"] or not row["method"]:
                    p.errors.append(f"{where}نوع («دریافت»/«پرداخت») یا روش («نقد»، «کارت»، «انتقال») نامعتبر است.")
                    continue
            elif key == "cheques":
                row["kind"] = CHEQUE_KINDS.get(row["kind"], "")
                status_text = row.get("status", "")
                if status_text not in CHEQUE_STATUS:
                    p.errors.append(f"{where}وضعیت چک «{status_text}» شناخته نشد (در جریان، وصول، پاس، برگشتی، خرج‌شده، عودت).")
                    continue
                row["action"] = CHEQUE_STATUS[status_text]
                if not row["kind"]:
                    p.errors.append(f"{where}نوع چک باید «دریافتی» یا «پرداختی» باشد.")
                    continue
                if row["kind"] == "issued" and not row.get("box"):
                    p.errors.append(f"{where}برای چک پرداختی «حساب بانکی» را بنویسید.")
                    continue
                if row["action"] == "clear" and not row.get("box"):
                    p.errors.append(f"{where}برای چک وصول یا پاس‌شده «حساب بانکی» را بنویسید.")
                    continue
                if row["action"] == "endorse" and (row["kind"] != "received" or not row.get("endorsee")):
                    p.errors.append(f"{where}چک خرج‌شده باید دریافتی باشد و ستون «خرج نزد» پر شود.")
                    continue
                if row["action"] in ("return",) and row["kind"] != "received":
                    p.errors.append(f"{where}«عودت» فقط برای چک دریافتی است.")
                    continue
            elif key == "accounts":
                row["kind"] = ACCOUNT_KINDS.get(row.get("kind", ""), "")
                if not row["kind"]:
                    p.errors.append(f"{where}نوع باید «صندوق»، «بانک» یا «تنخواه» باشد.")
                    continue
            elif key == "items":
                row["kind"] = "service" if row.get("kind") in ("خدمت", "خدمات", "service") else "goods"
            out.append(row)
        if out:
            p.rows[key] = out
    if not any(k in p.rows for k in ("invoices", "cash", "cheques", "expenses", "transfers", "parties", "items", "accounts")):
        p.errors.append("هیچ ردیفی برای ورود پیدا نشد.")
    return p


# --------------------------------------------------------------------------- posting
class _Resolver:
    """Finds (or, for people and boxes listed in the file, creates) the objects rows refer to."""

    def __init__(self, business: Business, actor: User, ip: str | None):
        from apps.commerce.models import Party
        from apps.inventory.models import Item
        from apps.ledger.models import Account
        from apps.treasury.models import FinancialAccount

        self.business, self.actor, self.ip = business, actor, ip
        self.parties = {_key(p.name): p for p in Party.objects.filter(business=business)}
        self.items = {_key(i.code): i for i in Item.objects.filter(business=business)}
        self.items_by_name = {_key(i.name): i for i in Item.objects.filter(business=business)}
        self.boxes = {_key(f.name): f for f in FinancialAccount.objects.filter(business=business)}
        self.accounts = {}
        for acc in Account.objects.filter(business=business, is_postable=True, is_active=True):
            self.accounts[_key(acc.code)] = acc
            self.accounts.setdefault(_key(acc.name), acc)
        self.created_parties = 0

    def party(self, name: str, *, customer: bool = False, vendor: bool = False):
        from apps.commerce.services import create_party, mark_party_role

        p = self.parties.get(_key(name))
        if p is None:
            p = create_party(business=self.business, name=name, is_customer=customer, is_vendor=vendor,
                             actor=self.actor, ip_address=self.ip)
            self.parties[_key(name)] = p
            self.created_parties += 1
        elif customer or vendor:
            mark_party_role(p, customer=customer, vendor=vendor)
        return p

    def box(self, name: str):
        fa = self.boxes.get(_key(name))
        if fa is None:
            raise ValidationError(f"صندوق یا حساب بانکی «{name}» پیدا نشد؛ آن را در برگهٔ «صندوق و بانک» بنویسید.")
        return fa

    def item(self, ref: str):
        it = self.items.get(_key(ref)) or self.items_by_name.get(_key(ref))
        if it is None:
            raise ValidationError(f"کالا با کد «{ref}» پیدا نشد؛ آن را در برگهٔ «کالاها» بنویسید.")
        return it

    def account(self, ref: str):
        acc = self.accounts.get(_key(ref))
        if acc is None:
            raise ValidationError(f"حساب «{ref}» در جدول حساب‌ها پیدا نشد (کد یا نام دقیق حساب را بنویسید).")
        return acc


def _post_masters(r: _Resolver, rows: dict[str, list[dict]]) -> dict[str, int]:
    from apps.commerce.services import create_party
    from apps.inventory.services import create_item
    from apps.treasury.models import FinancialAccount
    from apps.treasury.services import create_financial_account

    counts = {"accounts": 0, "parties": 0, "items": 0}
    for row in rows.get("accounts", []):
        if _key(row["name"]) in r.boxes:
            continue
        kind = row["kind"]
        fa = create_financial_account(
            business=r.business,
            account_type=FinancialAccount.TYPE_BANK if kind == "bank" else FinancialAccount.TYPE_CASH,
            name=row["name"], account_number=row.get("number", ""), actor=r.actor,
            negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING, ip_address=r.ip,
            is_petty_cash=kind == "petty",
        )
        r.boxes[_key(row["name"])] = fa
        counts["accounts"] += 1
    for row in rows.get("parties", []):
        if _key(row["name"]) in r.parties:
            continue
        customer = _key(row.get("customer", "")) in YES
        vendor = _key(row.get("vendor", "")) in YES
        p = create_party(business=r.business, name=row["name"], is_customer=customer or not vendor, is_vendor=vendor,
                         actor=r.actor, phone=row.get("phone", ""), group_name=row.get("group", ""), ip_address=r.ip)
        r.parties[_key(row["name"])] = p
        counts["parties"] += 1
    for row in rows.get("items", []):
        if _key(row["code"]) in r.items:
            continue
        it = create_item(business=r.business, item_type=row["kind"], code=row["code"], name=row["name"],
                         actor=r.actor, base_unit=row.get("unit") or "عدد",
                         default_sale_price=int(row.get("price") or 0), ip_address=r.ip)
        r.items[_key(row["code"])] = it
        r.items_by_name.setdefault(_key(row["name"]), it)
        counts["items"] += 1
    return counts


def _operations(rows: dict[str, list[dict]]) -> list[dict]:
    """Every document (and cheque status change) as one dated operation, in posting order."""
    ops: list[dict] = []
    invoices: dict[tuple[str, str], dict] = {}
    for row in rows.get("invoices", []):
        k = (row["kind"], row["number"])
        inv = invoices.get(k)
        if inv is None:
            inv = {"op": row["kind"], "sheet": "invoices", "row": row["row"], "date": row["date"],
                   "number": row["number"], "kind": row["kind"], "party": row["party"], "lines": []}
            invoices[k] = inv
            ops.append(inv)
        inv["lines"].append(row)
    for row in rows.get("cash", []):
        ops.append({"op": "cash", "sheet": "cash", **row})
    for row in rows.get("cheques", []):
        ops.append({"op": "cheque", "sheet": "cheques", **row})
        if row.get("action"):
            ops.append({"op": "cheque_status", "sheet": "cheques", **row,
                        "date": row.get("status_date") or max(row["date"], row["due"])})
    for row in rows.get("expenses", []):
        ops.append({"op": "expense", "sheet": "expenses", **row})
    for row in rows.get("transfers", []):
        ops.append({"op": "transfer", "sheet": "transfers", **row})
    ops.sort(key=lambda o: (o["date"], OP_ORDER[o["op"]], SHEET_ORDER.index(o["sheet"]), o["row"]))
    return ops


def _settle(r: _Resolver, number: str, inv_type: str, source_type: str, source_id: int, amount: int,
            invoices: dict) -> None:
    from apps.treasury.allocations import get_invoice_open_balance
    from apps.treasury.models import Allocation
    from apps.treasury.services import allocate_amount

    inv = invoices.get((inv_type, number))
    if inv is None:
        raise ValidationError(f"فاکتور {'فروش' if inv_type == 'sales' else 'خرید'} شمارهٔ «{number}» در برگهٔ فاکتورها نیست.")
    take = min(amount, get_invoice_open_balance(inv)["open_balance"])
    if take > 0:
        allocate_amount(business=r.business, source_type=source_type, source_id=source_id,
                        target_type=Allocation.TARGET_INVOICE, target_id=inv.id, amount_rial=take,
                        actor=r.actor, ip_address=r.ip)


def run_history(business: Business, rows: dict[str, list[dict]], actor: User, ip: str | None) -> dict[str, int]:
    """Post everything (caller decides commit or rollback). Raises ValidationError with sheet/row."""
    from apps.commerce.services import InvoiceLineInput, post_invoice
    from apps.treasury.cheques import change_cheque_status, register_cheque
    from apps.treasury.models import Allocation, CashTransaction
    from apps.treasury.services import post_cash_transaction

    T = CashTransaction
    r = _Resolver(business, actor, ip)
    counts = _post_masters(r, rows)
    counts.update({"invoices": 0, "cash": 0, "cheques": 0, "expenses": 0, "transfers": 0})
    invoices: dict[tuple[str, str], Any] = {}
    cheques: dict[int, Any] = {}
    for op in _operations(rows):
        day = datetime.date.fromisoformat(op["date"])
        try:
            if op["op"] in ("sales", "purchase"):
                party = r.party(op["party"], customer=op["kind"] == "sales", vendor=op["kind"] == "purchase")
                lines = []
                for ln in op["lines"]:
                    lines.append(InvoiceLineInput(
                        item=r.item(ln["item"]) if ln.get("item") else None,
                        expense_account=r.account(ln["expense"]) if ln.get("expense") and not ln.get("item") else None,
                        qty_milli=ln["qty"], unit_price_rial=ln["price"], line_discount_rial=ln.get("discount") or 0,
                        unit_name=ln.get("unit", ""), description=ln.get("desc", ""),
                    ))
                inv = post_invoice(business=business, invoice_type=op["kind"], effective_date=day, party=party,
                                   lines=lines, description=f"شمارهٔ {op['number']} در برنامهٔ قبلی",
                                   confirm_warnings=True, actor=actor, ip_address=ip)
                invoices[(op["kind"], op["number"])] = inv
                counts["invoices"] += 1
            elif op["op"] == "cash":
                receipt = op["kind"] == "receipt"
                party = r.party(op["party"], customer=receipt, vendor=not receipt)
                tx = post_cash_transaction(
                    business=business, tx_type=T.TX_RECEIPT if receipt else T.TX_PAYMENT, effective_date=day,
                    amount_rial=op["amount"], method=op["method"], financial_account=r.box(op["box"]), party=party,
                    description=op.get("desc", ""), confirm_warnings=True, actor=actor, ip_address=ip,
                )
                if op.get("invoice"):
                    _settle(r, op["invoice"], "sales" if receipt else "purchase", Allocation.SOURCE_CASH_TX, tx.id,
                            op["amount"], invoices)
                counts["cash"] += 1
            elif op["op"] == "cheque":
                received = op["kind"] == "received"
                party = r.party(op["party"], customer=received, vendor=not received)
                ch = register_cheque(
                    business=business, kind=op["kind"], party=party, amount_rial=op["amount"], serial=op["serial"],
                    sayad_id=op.get("sayad", ""), bank_name=op.get("bank", ""),
                    due_date=datetime.date.fromisoformat(op["due"]), effective_date=day,
                    financial_account=r.box(op["box"]) if not received else None, actor=actor, ip_address=ip,
                )
                cheques[op["row"]] = ch
                if op.get("invoice"):
                    _settle(r, op["invoice"], "sales" if received else "purchase",
                            Allocation.SOURCE_CHEQUE_IN if received else Allocation.SOURCE_CHEQUE_OUT, ch.id,
                            op["amount"], invoices)
                counts["cheques"] += 1
            elif op["op"] == "cheque_status":
                ch = cheques[op["row"]]
                change_cheque_status(
                    cheque=ch, action=op["action"], effective_date=day,
                    financial_account=r.box(op["box"]) if op["action"] == "clear" and op["kind"] == "received" else None,
                    endorsee=r.party(op["endorsee"], vendor=True) if op["action"] == "endorse" else None,
                    confirm_warnings=True, actor=actor, ip_address=ip,
                )
            elif op["op"] == "expense":
                post_cash_transaction(business=business, tx_type=T.TX_EXPENSE_CASH, effective_date=day,
                                      amount_rial=op["amount"], financial_account=r.box(op["box"]),
                                      contra_account=r.account(op["account"]), description=op.get("desc", ""),
                                      confirm_warnings=True, actor=actor, ip_address=ip)
                counts["expenses"] += 1
            elif op["op"] == "transfer":
                post_cash_transaction(business=business, tx_type=T.TX_TRANSFER, effective_date=day,
                                      amount_rial=op["amount"], financial_account=r.box(op["from"]),
                                      destination_financial_account=r.box(op["to"]), description=op.get("desc", ""),
                                      confirm_warnings=True, actor=actor, ip_address=ip)
                counts["transfers"] += 1
        except ValidationError as exc:
            raise ValidationError(f"{_where(op['sheet'], op['row'])}({format_jalali(day)}) {' '.join(exc.messages)}") from exc
    counts["new_people"] = r.created_parties
    return counts


# --------------------------------------------------------------------------- stage / commit
def stage_history(*, business: Business, file_name: str, file_bytes: bytes, actor: User,
                  ip_address: str | None = None) -> ImportBatch:
    require_business_permission(actor, business, PERM_MANUAL_JOURNAL, resource_type="ImportBatch",
                                ip_address=ip_address, action_label="stage_history_import")
    if not (file_name or "").lower().endswith(".xlsx"):
        raise ValidationError("فایل باید اکسل (.xlsx) باشد؛ فایل نمونه را دانلود کنید.")
    sha = hashlib.sha256(file_bytes).hexdigest()
    if ImportBatch.objects.filter(business=business, file_sha256=sha, status=ImportBatch.STATUS_COMMITTED).exists():
        raise ValidationError("این فایل پیش‌تر وارد شده است.")
    parsed = parse_rows(business, read_workbook(file_bytes))
    counts: dict[str, int] = {}
    if not parsed.errors:
        try:
            with transaction.atomic():
                counts = run_history(business, parsed.rows, actor, ip_address)
                raise DryRunRollback
        except DryRunRollback:
            pass
        except ValidationError as exc:
            parsed.errors.append(" ".join(exc.messages))
    summary = {
        "kind": "history",
        "sheet_rows": {SHEETS[k][0]: len(v) for k, v in parsed.rows.items()},
        "counts": counts,
        "errors": parsed.errors[:200],
        "warnings": parsed.warnings[:200],
        "error_count": len(parsed.errors),
        "warning_count": len(parsed.warnings),
        "valid_count": sum(len(v) for v in parsed.rows.values()),
        "normalized_rows": parsed.rows,
        "can_commit": not parsed.errors and bool(parsed.rows),
    }
    batch = ImportBatch.objects.create(
        business=business, import_type=ImportBatch.TYPE_HISTORY, file_name=file_name[:255], file_sha256=sha,
        status=ImportBatch.STATUS_STAGED, preview_summary=summary, created_by=actor,
    )
    record_audit_event(event_type="import_batch_staged", status=AuditEvent.STATUS_SUCCESS, business=business,
                       actor=actor, resource_type="ImportBatch", resource_id=str(batch.pk),
                       details={"import_type": "history", "errors": len(parsed.errors), "counts": counts},
                       ip_address=ip_address)
    return batch


def commit_history(*, batch: ImportBatch, actor: User, ip_address: str | None = None) -> ImportBatch:
    business = batch.business
    require_business_permission(actor, business, PERM_MANUAL_JOURNAL, resource_type="ImportBatch",
                                resource_id=str(batch.pk), ip_address=ip_address, action_label="commit_history_import")
    summary = batch.preview_summary or {}
    if batch.import_type != ImportBatch.TYPE_HISTORY or not summary.get("can_commit"):
        raise ValidationError("این فایل خطا دارد یا آمادهٔ ثبت نیست.")
    with transaction.atomic():
        locked = ImportBatch.objects.select_for_update().get(pk=batch.pk)
        if locked.status == ImportBatch.STATUS_COMMITTED:
            raise ValidationError("این فایل پیش‌تر ثبت شده است.")
        if ImportBatch.objects.filter(business=business, file_sha256=locked.file_sha256,
                                      status=ImportBatch.STATUS_COMMITTED).exists():
            raise ValidationError("این فایل پیش‌تر وارد شده است.")
        counts = run_history(business, summary["normalized_rows"], actor, ip_address)
        locked.status = ImportBatch.STATUS_COMMITTED
        locked.committed_at = timezone.now()
        locked.result_report = {"counts": counts}
        locked.save(update_fields=["status", "committed_at", "result_report"])
        record_audit_event(event_type="import_batch_committed", status=AuditEvent.STATUS_SUCCESS, business=business,
                           actor=actor, resource_type="ImportBatch", resource_id=str(locked.pk),
                           details={"import_type": "history", "counts": counts}, ip_address=ip_address)
    return locked


# --------------------------------------------------------------------------- sample workbook
SAMPLES: dict[str, list[list[str]]] = {
    "accounts": [["صندوق فروشگاه", "صندوق", ""], ["بانک ملت", "بانک", "1234567890"]],
    "parties": [["علی رضایی", "09121234567", "بله", "", "مشتریان"], ["پخش نمونه", "", "", "بله", ""]],
    "items": [["K-1", "کالای نمونه", "کالا", "عدد", "150000"], ["S-1", "خدمت نصب", "خدمت", "", "50000"]],
    "invoices": [
        ["100", "خرید", "1405/01/10", "پخش نمونه", "K-1", "", "10", "", "100000", "", ""],
        ["200", "فروش", "1405/01/15", "علی رضایی", "K-1", "", "2", "", "150000", "", ""],
        ["200", "فروش", "1405/01/15", "علی رضایی", "S-1", "", "1", "", "50000", "10000", "نصب در محل"],
        ["101", "خرید", "1405/01/20", "پخش نمونه", "", "6104", "1", "", "30000", "", "کرایهٔ حمل"],
    ],
    "cash": [
        ["دریافت", "1405/01/16", "علی رضایی", "200000", "کارت", "بانک ملت", "200", ""],
        ["پرداخت", "1405/01/21", "پخش نمونه", "500000", "انتقال", "بانک ملت", "100", ""],
    ],
    "cheques": [
        ["دریافتی", "1405/01/16", "علی رضایی", "90000", "778899", "", "ملی", "1405/02/16", "بانک ملت", "وصول", "1405/02/16", "", "200"],
        ["پرداختی", "1405/01/22", "پخش نمونه", "500000", "123001", "", "", "1405/03/01", "بانک ملت", "", "", "", "100"],
    ],
    "expenses": [["1405/01/25", "6103", "250000", "صندوق فروشگاه", "قبض برق"]],
    "transfers": [["1405/01/18", "بانک ملت", "صندوق فروشگاه", "300000", "برداشت از بانک"]],
}
HELP = [
    ("کلی", "هر برگه یک نوع سند است. برگه‌ای را که لازم ندارید پاک کنید یا خالی بگذارید. نام برگه‌ها و ستون‌ها را عوض نکنید."),
    ("مبلغ‌ها", "همهٔ مبلغ‌ها به واحد پولی که در تنظیمات برنامه انتخاب کرده‌اید (تومان یا ریال)."),
    ("تاریخ", "شمسی مثل 1405/01/15. همهٔ تاریخ‌ها باید در سال مالی بازِ برنامه باشند؛ برای سال‌های قبل اول آن سال‌ها را بسازید."),
    ("صندوق و بانک", "نام دقیق صندوق‌ها و حساب‌های بانکی. اگر پیش‌تر در برنامه ساخته‌اید لازم نیست."),
    ("اشخاص", "نام دقیق. شخصی که در برگه‌های دیگر آمده ولی اینجا نیست، خودکار ساخته می‌شود."),
    ("کالاها", "کد یکتا. نوع: «کالا» یا «خدمت». در فاکتورها با همین کد صدا زده می‌شوند."),
    ("فاکتورها", "هر ردیف یک قلم است؛ قلم‌های یک فاکتور شمارهٔ یکسان دارند. نوع: «فروش» یا «خرید». برای خرید خدمت یا هزینه به‌جای «کد کالا»، کد یا نام «حساب هزینه» را بنویسید. فاکتورها نسیه ثبت می‌شوند؛ پول را در برگهٔ دریافت و پرداخت بنویسید."),
    ("دریافت و پرداخت", "نوع: «دریافت» یا «پرداخت». روش: «نقد»، «کارت» یا «انتقال». «بابت فاکتور» = شمارهٔ فاکتور در همین فایل (اختیاری)؛ آن فاکتور تسویه می‌شود."),
    ("چک‌ها", "نوع: «دریافتی» یا «پرداختی». وضعیت فعلی: خالی (در جریان)، «وصول»، «پاس»، «برگشتی»، «خرج‌شده» (با «خرج نزد») یا «عودت». «تاریخ وضعیت» اگر خالی باشد سررسید حساب می‌شود. چک پرداختی و چک وصول‌شده «حساب بانکی» می‌خواهند."),
    ("هزینه‌ها", "«حساب هزینه» کد یا نام حساب در جدول حساب‌ها، مثل 6103 (آب، برق، گاز و تلفن)."),
    ("ترتیب ثبت", "سندها به ترتیب تاریخ ثبت می‌شوند؛ در یک روز اول خریدها، بعد فروش‌ها و بعد پول. اگر موجودی کالا یا صندوق منفی شود و برنامه اجازه ندهد، ردیف مقصر در پیش‌نمایش نشان داده می‌شود."),
    ("امنیت", "پیش‌نمایش همه‌چیز را آزمایشی ثبت و بعد پاک می‌کند؛ تا «ثبت قطعی» را نزنید چیزی ذخیره نمی‌شود. ثبت قطعی همه یا هیچ است."),
]


def history_template_bytes() -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    guide = wb.active
    guide.title = "راهنما"
    guide.sheet_view.rightToLeft = True
    guide.append(["موضوع", "توضیح"])
    for cell in guide[1]:
        cell.font = Font(bold=True)
    for row in HELP:
        guide.append(list(row))
    guide.column_dimensions["A"].width = 18
    guide.column_dimensions["B"].width = 110
    for key in SHEET_ORDER:
        title, columns = SHEETS[key]
        ws = wb.create_sheet(title)
        ws.sheet_view.rightToLeft = True
        ws.append([col for _f, col, _r in columns])
        for cell, (_f, _c, required) in zip(ws[1], columns):
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor="FDE68A" if required else "DBEAFE")
        for sample in SAMPLES.get(key, []):
            ws.append(sample)
        for idx in range(1, len(columns) + 1):
            ws.column_dimensions[ws.cell(row=1, column=idx).column_letter].width = 16
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

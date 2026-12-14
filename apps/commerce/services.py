"""Commerce services: Parties, Invoices (P-01, P-02, P-05, P-06), Returns (P-04, P-07), Preflight, Reversal."""

from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Callable, Iterable, Sequence

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.commerce.models import Invoice, InvoiceLine, Party, ProvisionalCostSettlement, VatParameter
from apps.core.idempotency import acquire_idempotency_slot, complete_idempotency_slot
from apps.core.locking import acquire_posting_locks
from apps.core.models import AuditEvent, Business, DocumentCounter, User
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_APPLY_DISCOUNT,
    PERM_MANAGE_SETTINGS,
    PERM_POST_DOCUMENT,
    PERM_REVERSE_DOCUMENT,
)
from apps.core.services import (
    has_business_permission,
    record_audit_event,
    require_business_permission,
)
from apps.core.types import gregorian_to_jalali, multiply_qty_price_rial, normalize_digits, round_half_up_abs, to_persian_digits
from apps.inventory.models import Item, StockBalance, StockMovement, UnitConversion, Warehouse
from apps.inventory.services import (
    check_backdated_stock_floor,
    ensure_default_warehouse,
    lock_stock_balances_for_items,
    preview_outbound_cost,
    record_inbound_stock,
    record_outbound_stock,
    reverse_stock_movements_for_source,
)
from apps.inventory.source_types import (
    SRC_INVOICE_PURCHASE,
    SRC_INVOICE_PURCHASE_RETURN,
    SRC_INVOICE_SALES,
    SRC_INVOICE_SALES_RETURN,
)
from apps.ledger.models import Account, FiscalYear, JournalEntry
from apps.ledger.services import (
    JournalLineInput,
    post_journal_entry,
    reverse_journal_entry,
    verify_source_parity,
)

WALKIN_PARTY_NAME = "مشتری متفرقه"


VAT_DEFAULT_YEAR, VAT_DEFAULT_RATE = 1405, 10  # owner-verified: 9% (art. 7) + 1% (budget law 1405)


def vat_rate_percent(business: Business, effective_date: datetime.date) -> int:
    """Yearly VAT rate parameter.

    Review 2026-12-13: the 10% default is the verified 1405 rate only; a
    taxable line in another year without its own parameter is refused
    instead of silently using the 1405 rate.
    """
    year = gregorian_to_jalali(effective_date).year
    row = VatParameter.objects.filter(business=business, year=year).first()
    if row is not None:
        return int(row.rate_percent)
    if year == VAT_DEFAULT_YEAR:
        return VAT_DEFAULT_RATE
    raise ValidationError(
        f"نرخ مالیات بر ارزش افزودهٔ سال {to_persian_digits(str(year))} ثبت نشده است؛ "
        "اول نرخ مصوب همان سال را در تنظیمات مالیات ثبت کنید."
    )

_PRE_REVERSE_VALIDATORS: list[Callable[[Invoice], None]] = []
_POST_RETURN_HOOKS: list[Callable[[Invoice, User, str | None], None]] = []
_POST_RETURN_REVERSE_HOOKS: list[Callable[[Invoice, User, str], None]] = []


def register_pre_reverse_validator(fn: Callable[[Invoice], None]) -> None:
    """Register a validation hook invoked before reversing an Invoice (avoids circular imports)."""
    if fn not in _PRE_REVERSE_VALIDATORS:
        _PRE_REVERSE_VALIDATORS.append(fn)


def register_post_return_hook(fn: Callable[[Invoice, User, str | None], None]) -> None:
    """Register a hook invoked inside atomic() after posting a sales/purchase return (Fix-07)."""
    if fn not in _POST_RETURN_HOOKS:
        _POST_RETURN_HOOKS.append(fn)


def register_post_return_reverse_hook(fn: Callable[[Invoice, User, str], None]) -> None:
    """Register a hook invoked inside atomic() when reversing a return invoice (Fix-07)."""
    if fn not in _POST_RETURN_REVERSE_HOOKS:
        _POST_RETURN_REVERSE_HOOKS.append(fn)


def is_allowed_purchase_expense_account(acc: Account | None) -> bool:
    """Fix-09 (P-06): Allow group 6, 1107, 1201, and non-system active postable 11xx/12xx except 1101..1106."""
    if acc is None or not acc.is_active or not acc.is_postable:
        return False
    code = acc.code
    if code.startswith("6"):
        return True
    if code in ("1107", "1201"):
        return True
    if (
        (code.startswith("11") or code.startswith("12"))
        and code not in {"1101", "1102", "1103", "1104", "1105", "1106"}
        and not acc.is_system
    ):
        return True
    return False


@dataclass(frozen=True)
class InvoiceLineInput:
    """Input line for sales/purchase invoice or return."""

    item: Item | int | str | None = None
    expense_account: Account | str | int | None = None
    qty_milli: int = 0
    unit_price_rial: int = 0
    line_discount_rial: int = 0
    unit_name: str = ""
    reference_line: InvoiceLine | int | None = None
    description: str = ""


def resolve_line_unit(item, unit_name: str, qty_milli: int, *, row: int | None = None) -> tuple[str, int, int]:
    """Fix-25: (unit name, factor_milli, base qty_milli) for a quantity typed in the line's unit.

    An unknown unit or a quantity that does not convert exactly to the base unit is rejected.
    """
    prefix = f"ردیف {row}: " if row else ""
    if item is None:
        return "واحد", 1000, qty_milli
    if not unit_name or unit_name == item.base_unit:
        return item.base_unit, 1000, qty_milli
    uc = UnitConversion.objects.filter(item=item, unit_name=unit_name).first()
    if uc is None:
        raise ValidationError(f"{prefix}واحد «{unit_name}» برای این کالا تعریف نشده است.")
    if (qty_milli * uc.factor_milli) % 1000 != 0:
        raise ValidationError(
            f"{prefix}تبدیل این تعداد {uc.unit_name} به {item.base_unit} دقیق نیست؛ تعداد را به {item.base_unit} وارد کنید."
        )
    return uc.unit_name, uc.factor_milli, qty_milli * uc.factor_milli // 1000


def _unit_fields(cl: dict[str, Any]) -> dict[str, int]:
    return {
        "qty_in_unit_milli": cl.get("qty_in_unit_milli", cl["qty_milli"]),
        "unit_price_in_unit_rial": cl.get("unit_price_in_unit_rial", cl["unit_price_rial"]),
    }


def _stored_line_input(ln: InvoiceLine) -> InvoiceLineInput:
    """Rebuild the input of a saved (draft) line, in the unit it was entered in."""
    alt = ln.uses_alt_unit and ln.reference_line_id is None
    return InvoiceLineInput(
        item=ln.item,
        expense_account=ln.expense_account,
        qty_milli=ln.qty_in_unit_milli if alt else ln.qty_milli,
        unit_price_rial=ln.unit_price_in_unit_rial if alt else ln.unit_price_rial,
        unit_name=(ln.item_snapshot or {}).get("unit_name", "") if alt else "",
        line_discount_rial=ln.line_discount_rial,
        reference_line=ln.reference_line,
        description=ln.description,
    )


def allocate_proportional(total_amount: int, weights: Sequence[int]) -> list[int]:
    """Largest Remainder (Hamilton) proportional allocation with tie-break by smallest index."""
    if isinstance(total_amount, (float, bool)) or not isinstance(total_amount, int):
        raise TypeError("total_amount must be integer Rials")
    if total_amount < 0:
        raise ValidationError("مبلغ سرشکن نمی‌تواند منفی باشد.")
    n = len(weights)
    if n == 0:
        if total_amount != 0:
            raise ValidationError("ردیفی برای سرشکن مبلغ وجود ندارد.")
        return []
    if total_amount == 0:
        return [0] * n

    total_weight = sum(weights)
    if total_weight <= 0:
        raise ValidationError("مجموع وزن‌ها برای سرشکن باید مثبت باشد.")

    allocations: list[int] = []
    remainders: list[tuple[Fraction, int]] = []
    for idx, w in enumerate(weights):
        if w < 0:
            raise ValidationError("وزن سرشکن نمی‌تواند منفی باشد.")
        exact = Fraction(total_amount * w, total_weight)
        floor_val = exact.numerator // exact.denominator
        allocations.append(floor_val)
        remainders.append((exact - floor_val, idx))

    leftover = total_amount - sum(allocations)
    remainders.sort(key=lambda pair: (-pair[0], pair[1]))
    for i in range(leftover):
        _, target_idx = remainders[i]
        allocations[target_idx] += 1

    return allocations


def cumulative_slice(
    orig_total: int, orig_qty: int, prev_cum_qty: int, new_cum_qty: int
) -> int:
    """Cumulative proportional rounding without 1-Rial drift (Section 10 & T-06)."""
    if orig_qty <= 0:
        return 0
    prev_cum = (
        round_half_up_abs(Fraction(orig_total * prev_cum_qty, orig_qty))
        if prev_cum_qty > 0
        else 0
    )
    if new_cum_qty >= orig_qty:
        new_cum = orig_total
    else:
        new_cum = round_half_up_abs(Fraction(orig_total * new_cum_qty, orig_qty))
    return new_cum - prev_cum


def ensure_walkin_party(business: Business) -> Party:
    """Idempotently ensure the system walk-in customer 'مشتری متفرقه' exists."""
    party = Party.objects.filter(business=business, is_system=True).first()
    if party is not None:
        return party
    return Party.objects.create(
        business=business,
        name=WALKIN_PARTY_NAME,
        is_customer=True,
        is_vendor=False,
        is_system=True,
        is_active=True,
    )


def mark_party_role(party: Party | None, *, customer: bool = False, vendor: bool = False) -> None:
    """Section 12-3: fill is_customer / is_vendor automatically from the documents a person has.

    Never clears a flag; the walk-in customer is never marked as a vendor.
    """
    if party is None:
        return
    changes: dict[str, bool] = {}
    if customer and not party.is_customer:
        changes["is_customer"] = True
    if vendor and not party.is_vendor and not party.is_system:
        changes["is_vendor"] = True
    if changes:
        Party.objects.filter(pk=party.pk).update(**changes)
        for key, val in changes.items():
            setattr(party, key, val)


def create_party(
    *,
    business: Business,
    name: str,
    actor: User,
    is_customer: bool = False,
    is_vendor: bool = False,
    phone: str = "",
    addresses: list[str] | None = None,
    payment_terms: str = "",
    group_name: str = "",
    ip_address: str | None = None,
) -> Party:
    """Create a Party (customer/vendor/both)."""
    require_business_permission(
        actor,
        business,
        PERM_ADD_ACCOUNT,
        resource_type="Party",
        ip_address=ip_address,
        action_label="create_party",
    )

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValidationError("نام شخص الزامی است.")

    with transaction.atomic():
        party = Party.objects.create(
            business=business,
            name=clean_name,
            is_customer=is_customer,
            is_vendor=is_vendor,
            is_system=False,
            phone=normalize_digits(phone or ""),
            addresses=list(addresses or []),
            payment_terms=(payment_terms or "").strip(),
            group_name=(group_name or "").strip(),
            is_active=True,
        )
        record_audit_event(
            event_type="party_created",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="Party",
            resource_id=str(party.pk),
            details={"name": party.name, "is_customer": is_customer, "is_vendor": is_vendor},
            ip_address=ip_address,
        )
    return party


def update_party(
    *,
    party: Party,
    actor: User,
    name: str,
    is_customer: bool | None = None,
    is_vendor: bool | None = None,
    phone: str = "",
    addresses: list[str] | None = None,
    payment_terms: str = "",
    group_name: str = "",
    is_active: bool = True,
    ip_address: str | None = None,
) -> Party:
    """Update a non-system Party."""
    require_business_permission(
        actor,
        party.business,
        PERM_ADD_ACCOUNT,
        resource_type="Party",
        resource_id=str(party.pk),
        ip_address=ip_address,
        action_label="update_party",
    )
    if party.is_system:
        raise ValidationError("ویرایش شخص سیستمی مجاز نیست.")

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValidationError("نام شخص الزامی است.")

    party.name = clean_name
    if is_customer is not None:
        party.is_customer = is_customer
    if is_vendor is not None:
        party.is_vendor = is_vendor
    party.phone = normalize_digits(phone or "")
    if addresses is not None:
        party.addresses = list(addresses)
    party.payment_terms = (payment_terms or "").strip()
    party.group_name = (group_name or "").strip()
    party.is_active = is_active
    party.save()

    record_audit_event(
        event_type="party_updated",
        status=AuditEvent.STATUS_SUCCESS,
        business=party.business,
        actor=actor,
        resource_type="Party",
        resource_id=str(party.pk),
        details={"name": party.name},
        ip_address=ip_address,
    )
    return party


def _resolve_party(business: Business, ref: Party | int) -> Party | None:
    if isinstance(ref, Party):
        return ref if ref.business_id == business.id else None
    if isinstance(ref, int) and not isinstance(ref, bool):
        return Party.objects.filter(business=business, pk=ref).first()
    return None


def _resolve_item(business: Business, ref: Item | int | str | None) -> Item | None:
    if ref is None:
        return None
    if isinstance(ref, Item):
        # Review 2026-12-14 (Gemini G-1): always read the row, so the plan
        # rebuilt under the posting locks sees the item as it is now.
        return Item.objects.filter(business=business, pk=ref.pk).first() if ref.pk else None
    if isinstance(ref, int) and not isinstance(ref, bool):
        return Item.objects.filter(business=business, pk=ref).first()
    if isinstance(ref, str):
        code = normalize_digits(ref)
        if code:
            return Item.objects.filter(business=business, code=code).first()
    return None


def _resolve_expense_account(
    business: Business, ref: Account | str | int | None
) -> Account | None:
    if ref is None:
        return None
    if isinstance(ref, Account):
        return ref if ref.business_id == business.id else None
    if isinstance(ref, int) and not isinstance(ref, bool):
        return Account.objects.filter(business=business, pk=ref).first()
    if isinstance(ref, str):
        code = normalize_digits(ref)
        if code:
            return Account.objects.filter(business=business, code=code).first()
    return None


def _coerce_line(item: InvoiceLineInput | dict) -> InvoiceLineInput:
    if isinstance(item, InvoiceLineInput):
        return item
    if isinstance(item, dict):
        return InvoiceLineInput(**item)
    raise TypeError(f"Unsupported invoice line type: {type(item).__name__}")


def _compute_invoice_plan(
    *,
    business: Business,
    invoice_type: str,
    effective_date: datetime.date,
    party: Party,
    lines: Sequence[InvoiceLineInput],
    invoice_discount_rial: int = 0,
    direct_cost_rial: int = 0,
    refunded_direct_cost_rial: int = 0,
    reference_invoice: Invoice | None = None,
) -> dict[str, Any]:
    """Validate and compute server-side amounts/allocations without mutating DB."""
    if invoice_type not in (
        Invoice.TYPE_SALES,
        Invoice.TYPE_PURCHASE,
        Invoice.TYPE_SALES_RETURN,
        Invoice.TYPE_PURCHASE_RETURN,
    ):
        raise ValidationError("نوع فاکتور نامعتبر است.")

    if not party.is_active:
        raise ValidationError("شخص غیرفعال است.")
    if invoice_type in (Invoice.TYPE_PURCHASE, Invoice.TYPE_PURCHASE_RETURN) and party.is_system:
        raise ValidationError("«مشتری متفرقه» فقط برای فروش است؛ برای خرید یک شخص انتخاب کنید.")

    for val_name, val in (
        ("invoice_discount_rial", invoice_discount_rial),
        ("direct_cost_rial", direct_cost_rial),
        ("refunded_direct_cost_rial", refunded_direct_cost_rial),
    ):
        if isinstance(val, (float, bool)) or not isinstance(val, int):
            raise TypeError(f"{val_name} must be integer Rials")
        if val < 0:
            raise ValidationError(f"{val_name} نمی‌تواند منفی باشد.")

    if not lines:
        raise ValidationError("فاکتور باید دست‌کم یک ردیف داشته باشد.")

    if invoice_type in (Invoice.TYPE_SALES_RETURN, Invoice.TYPE_PURCHASE_RETURN):
        if reference_invoice is None or reference_invoice.business_id != business.id:
            raise ValidationError("فاکتور مرجع برای برگشت یافت نشد.")
        if reference_invoice.status != Invoice.STATUS_POSTED:
            raise ValidationError("فاکتور مرجع باید در وضعیت قطعی باشد.")
        expected_ref_type = (
            Invoice.TYPE_SALES
            if invoice_type == Invoice.TYPE_SALES_RETURN
            else Invoice.TYPE_PURCHASE
        )
        if reference_invoice.invoice_type != expected_ref_type:
            raise ValidationError("نوع فاکتور مرجع با نوع برگشت همخوان نیست.")
        if reference_invoice.party_id != party.id:
            raise ValidationError("شخص فاکتور برگشت باید همان شخص فاکتور مرجع باشد.")
        if effective_date < reference_invoice.effective_date:
            raise ValidationError("تاریخ فاکتور برگشت نمی‌تواند پیش از تاریخ فاکتور مرجع باشد.")

        return _compute_return_plan(
            business=business,
            invoice_type=invoice_type,
            reference_invoice=reference_invoice,
            lines=lines,
            refunded_direct_cost_rial=refunded_direct_cost_rial,
        )

    if refunded_direct_cost_rial != 0:
        raise ValidationError("کرایه مسترد فقط برای برگشت خرید کاربرد دارد.")
    if invoice_type == Invoice.TYPE_SALES and direct_cost_rial != 0:
        raise ValidationError("هزینهٔ مستقیم تأمین‌کننده فقط روی فاکتور خرید مجاز است.")

    computed_lines: list[dict[str, Any]] = []
    has_goods = False

    for idx, line in enumerate(lines, start=1):
        for name, val in (
            ("qty_milli", line.qty_milli),
            ("unit_price_rial", line.unit_price_rial),
            ("line_discount_rial", line.line_discount_rial),
        ):
            if isinstance(val, (float, bool)) or not isinstance(val, int):
                raise TypeError(f"{name} must be integer")

        if line.qty_milli <= 0:
            raise ValidationError(f"ردیف {idx}: تعداد باید مثبت باشد.")
        if line.unit_price_rial < 0 or line.line_discount_rial < 0:
            raise ValidationError(f"ردیف {idx}: قیمت و تخفیف نمی‌توانند منفی باشند.")

        item_obj = _resolve_item(business, line.item)
        exp_acc = _resolve_expense_account(business, line.expense_account)

        if invoice_type == Invoice.TYPE_SALES:
            if item_obj is None or not item_obj.is_active:
                raise ValidationError(f"ردیف {idx}: کالا/خدمت فعال یافت نشد.")
            if exp_acc is not None:
                raise ValidationError(f"ردیف {idx}: حساب هزینه در فاکتور فروش کاربرد ندارد.")
        else:
            # Purchase: either Item (goods or service with expense account) or direct 61xx expense
            if item_obj is not None:
                if not item_obj.is_active:
                    raise ValidationError(f"ردیف {idx}: کالا/خدمت غیرفعال است.")
                if item_obj.item_type == Item.TYPE_SERVICE:
                    if exp_acc is None:
                        exp_acc = Account.objects.filter(
                            business=business, code="6108", is_active=True, is_postable=True
                        ).first()
                    if not is_allowed_purchase_expense_account(exp_acc):
                        raise ValidationError(f"ردیف {idx}: حساب انتخاب‌شده برای خرید خدمت مجاز نیست.")
                else:
                    if exp_acc is not None:
                        raise ValidationError(f"ردیف {idx}: ردیف کالایی نباید حساب هزینه داشته باشد.")
            else:
                if not is_allowed_purchase_expense_account(exp_acc):
                    raise ValidationError(f"ردیف {idx}: انتخاب کالا یا حساب مجاز (گروه ۶، ۱۱۰۷، ۱۲۰۱ یا معین غیرسیستمی ۱۱/۱۲) الزامی است.")

        # Fix-25: qty and price are in the line's unit; only the stock quantity is converted.
        unit_name, factor_milli, base_qty_milli = resolve_line_unit(
            item_obj, line.unit_name, line.qty_milli, row=idx
        )
        if factor_milli == 1000:
            base_unit_price = line.unit_price_rial
        else:
            base_unit_price = round_half_up_abs(Fraction(line.unit_price_rial * 1000, factor_milli))

        if item_obj is not None and item_obj.is_integer_only and base_qty_milli % 1000 != 0:
            raise ValidationError(f"ردیف {idx}: کالای «{item_obj.name}» فقط تعداد صحیح می‌پذیرد.")

        gross = multiply_qty_price_rial(line.qty_milli, line.unit_price_rial)
        if item_obj is not None and item_obj.item_type == Item.TYPE_GOODS:
            has_goods = True
            if gross == 0:
                raise ValidationError(
                    f"ردیف {to_persian_digits(idx)}: مبلغ ردیف کالایی غیررایگان پس از گردکردن نمی‌تواند صفر باشد."
                )

        if line.line_discount_rial > gross:
            raise ValidationError(f"ردیف {to_persian_digits(idx)}: تخفیف ردیف نمی‌تواند از مبلغ ناخالص بیشتر باشد.")

        net_after_line_disc = gross - line.line_discount_rial
        snap = {}
        if item_obj is not None:
            snap = {
                "id": item_obj.id,
                "code": item_obj.code,
                "name": item_obj.name,
                "item_type": item_obj.item_type,
                "base_unit": item_obj.base_unit,
                "unit_name": unit_name,
                "factor_milli": factor_milli,
                "revenue_account_code": item_obj.revenue_account.code,
                "tax_label": item_obj.tax_label,
            }

        computed_lines.append(
            {
                "line_no": idx,
                "item": item_obj,
                "item_snapshot": snap,
                "tax_label_snapshot": item_obj.tax_label if item_obj is not None else Item.TAX_UNKNOWN,
                "expense_account": exp_acc,
                "qty_milli": base_qty_milli,
                "unit_price_rial": base_unit_price,
                "qty_in_unit_milli": line.qty_milli,
                "unit_price_in_unit_rial": line.unit_price_rial,
                "unit_name": unit_name,
                "factor_milli": factor_milli,
                "gross_amount_rial": gross,
                "line_discount_rial": line.line_discount_rial,
                "net_after_line_discount": net_after_line_disc,
                "description": line.description.strip(),
            }
        )

    total_after_line_disc = sum(cl["net_after_line_discount"] for cl in computed_lines)
    if invoice_discount_rial > total_after_line_disc:
        raise ValidationError("تخفیف کلی فاکتور نمی‌تواند از جمع خالص ردیف‌ها بیشتر باشد.")

    if invoice_type == Invoice.TYPE_PURCHASE and direct_cost_rial > 0 and not has_goods:
        raise ValidationError(
            "درج هزینهٔ مستقیم تأمین‌کننده فقط زمانی مجاز است که فاکتور خرید دست‌کم یک ردیف کالایی داشته باشد."
        )

    # Allocate invoice_discount_rial across all lines
    inv_disc_shares = allocate_proportional(
        invoice_discount_rial,
        [cl["net_after_line_discount"] for cl in computed_lines],
    )
    for cl, share in zip(computed_lines, inv_disc_shares):
        cl["allocated_invoice_discount_rial"] = share
        cl["net_amount_rial"] = cl["net_after_line_discount"] - share
        cl["allocated_direct_cost_rial"] = 0

    # Allocate direct_cost_rial across goods lines only (D-02)
    if invoice_type == Invoice.TYPE_PURCHASE and direct_cost_rial > 0:
        goods_indices = [
            i
            for i, cl in enumerate(computed_lines)
            if cl["item"] is not None and cl["item"].item_type == Item.TYPE_GOODS
        ]
        goods_weights = [computed_lines[i]["net_amount_rial"] for i in goods_indices]
        dc_shares = allocate_proportional(direct_cost_rial, goods_weights)
        for i, dc in zip(goods_indices, dc_shares):
            computed_lines[i]["allocated_direct_cost_rial"] = dc

    # Phase 11 VAT: tax-exclusive prices; only «مشمول» lines are taxed and
    # only while the business switch is on. Exempt/unknown lines stay 0.
    has_taxable = any(cl["tax_label_snapshot"] == Item.TAX_TAXABLE for cl in computed_lines)
    rate = vat_rate_percent(business, effective_date) if (business.vat_enabled and has_taxable) else 0
    for cl in computed_lines:
        if rate and cl["tax_label_snapshot"] == Item.TAX_TAXABLE:
            cl["tax_rate_percent_snapshot"] = rate
            cl["tax_amount_rial"] = round_half_up_abs(
                Fraction(cl["net_amount_rial"] * rate, 100)
            )
        else:
            cl["tax_rate_percent_snapshot"] = 0
            cl["tax_amount_rial"] = 0
    tax_total = sum(cl["tax_amount_rial"] for cl in computed_lines)

    gross_total = sum(cl["gross_amount_rial"] for cl in computed_lines)
    net_total = sum(cl["net_amount_rial"] for cl in computed_lines) + tax_total + (
        direct_cost_rial if invoice_type == Invoice.TYPE_PURCHASE else 0
    )

    return {
        "computed_lines": computed_lines,
        "gross_total_rial": gross_total,
        "tax_total_rial": tax_total,
        "net_total_rial": net_total,
    }


def _compute_return_plan(
    *,
    business: Business,
    invoice_type: str,
    reference_invoice: Invoice,
    lines: Sequence[InvoiceLineInput],
    refunded_direct_cost_rial: int = 0,
) -> dict[str, Any]:
    """Validate and compute cumulative-rounded return lines (P-04 / P-07)."""
    ref_lines = {
        rl.id: rl
        for rl in reference_invoice.lines.select_related("item", "expense_account")
    }
    computed_lines: list[dict[str, Any]] = []
    seen_ref_ids: set[int] = set()
    total_direct_cost_share = 0

    for idx, line in enumerate(lines, start=1):
        if isinstance(line.qty_milli, (float, bool)) or not isinstance(line.qty_milli, int):
            raise TypeError("qty_milli must be integer")
        if line.qty_milli <= 0:
            raise ValidationError(f"ردیف {idx}: تعداد برگشت باید مثبت باشد.")

        ref_id = (
            line.reference_line.id
            if isinstance(line.reference_line, InvoiceLine)
            else line.reference_line
        )
        if not ref_id or ref_id not in ref_lines:
            raise ValidationError(f"ردیف {idx}: ردیف مرجع در فاکتور اصلی یافت نشد.")
        if ref_id in seen_ref_ids:
            raise ValidationError(f"ردیف {idx}: ردیف مرجع تکراری است.")
        seen_ref_ids.add(ref_id)

        orig_line = ref_lines[ref_id]
        if orig_line.item and orig_line.item.is_integer_only and line.qty_milli % 1000 != 0:
            raise ValidationError(f"ردیف {idx}: کالای «{orig_line.item.name}» فقط تعداد صحیح می‌پذیرد.")

        prev_agg = InvoiceLine.objects.filter(
            reference_line=orig_line,
            invoice__status=Invoice.STATUS_POSTED,
        ).aggregate(
            qty=Sum("qty_milli"),
            net=Sum("net_amount_rial"),
            tax=Sum("tax_amount_rial"),
            dc=Sum("allocated_direct_cost_rial"),
            cost=Sum("total_cost_rial"),
        )
        prev_returned_qty = int(prev_agg["qty"] or 0)
        prev_actual_net = int(prev_agg["net"] or 0)
        prev_actual_tax = int(prev_agg.get("tax") or 0)
        prev_actual_dc = int(prev_agg["dc"] or 0)
        prev_actual_cost = int(prev_agg["cost"] or 0)

        remaining_qty = orig_line.qty_milli - prev_returned_qty
        if line.qty_milli > remaining_qty:
            raise ValidationError(
                f"ردیف {idx}: تعداد برگشتی ({line.qty_milli}) از مانده قابل برگشت ({remaining_qty}) بیشتر است."
            )

        new_cum_qty = prev_returned_qty + line.qty_milli

        def _actual_slice(orig_total: int, prev_actual: int) -> int:
            if orig_line.qty_milli <= 0:
                return 0
            if new_cum_qty >= orig_line.qty_milli:
                target_cum = orig_total
            else:
                target_cum = round_half_up_abs(
                    Fraction(orig_total * new_cum_qty, orig_line.qty_milli)
                )
            return target_cum - prev_actual

        ret_net = _actual_slice(orig_line.net_amount_rial, prev_actual_net)
        # Return reverses the original line's frozen tax, whatever the
        # current switch/rate is.
        ret_tax = _actual_slice(orig_line.tax_amount_rial, prev_actual_tax)

        if invoice_type == Invoice.TYPE_SALES_RETURN:
            if orig_line.item and orig_line.item.item_type == Item.TYPE_GOODS:
                ret_cost = _actual_slice(orig_line.final_total_cost_rial, prev_actual_cost)
            else:
                ret_cost = 0
            ret_dc_share = 0
        else:
            # Purchase return: slice on capitalized cost & direct cost share from actual posted returns
            ret_dc_share = _actual_slice(orig_line.allocated_direct_cost_rial, prev_actual_dc)
            ret_cost = ret_net + ret_dc_share
            total_direct_cost_share += ret_dc_share

        orig_factor = (orig_line.item_snapshot or {}).get("factor_milli") or 1000
        if orig_line.uses_alt_unit and (line.qty_milli * 1000) % orig_factor == 0:
            ret_qty_in_unit = line.qty_milli * 1000 // orig_factor
            ret_price_in_unit = orig_line.unit_price_in_unit_rial
        elif orig_line.uses_alt_unit:
            ret_qty_in_unit, ret_price_in_unit = 0, 0
        else:
            ret_qty_in_unit, ret_price_in_unit = line.qty_milli, orig_line.unit_price_rial

        computed_lines.append(
            {
                "line_no": idx,
                "reference_line": orig_line,
                "qty_in_unit_milli": ret_qty_in_unit,
                "unit_price_in_unit_rial": ret_price_in_unit,
                "item": orig_line.item,
                "item_snapshot": dict(orig_line.item_snapshot),
                "tax_label_snapshot": orig_line.tax_label_snapshot,
                "tax_rate_percent_snapshot": orig_line.tax_rate_percent_snapshot,
                "tax_amount_rial": ret_tax,
                "expense_account": orig_line.expense_account,
                "qty_milli": line.qty_milli,
                "unit_price_rial": orig_line.unit_price_rial,
                "gross_amount_rial": ret_net,
                "line_discount_rial": 0,
                "allocated_invoice_discount_rial": 0,
                "allocated_direct_cost_rial": ret_dc_share,
                "net_amount_rial": ret_net,
                "returned_cost_rial": ret_cost,
                "description": line.description.strip() or orig_line.description,
            }
        )

    tax_total = sum(cl["tax_amount_rial"] for cl in computed_lines)
    if invoice_type == Invoice.TYPE_PURCHASE_RETURN:
        if refunded_direct_cost_rial > total_direct_cost_share:
            raise ValidationError(
                "مبلغ کرایه مسترد نمی‌تواند از سهم کرایه ردیف‌های برگشتی بیشتر باشد."
            )
        net_total = sum(cl["net_amount_rial"] for cl in computed_lines) + refunded_direct_cost_rial + tax_total
    else:
        if refunded_direct_cost_rial != 0:
            raise ValidationError("کرایه مسترد در برگشت فروش کاربرد ندارد.")
        net_total = sum(cl["net_amount_rial"] for cl in computed_lines) + tax_total

    return {
        "computed_lines": computed_lines,
        "gross_total_rial": sum(cl["net_amount_rial"] for cl in computed_lines),
        "tax_total_rial": tax_total,
        "net_total_rial": net_total,
        "total_direct_cost_share": total_direct_cost_share,
    }


def _compute_invoice_payload_hash(
    *,
    business_id: int,
    invoice_type: str,
    effective_date: datetime.date,
    party_id: int,
    reference_invoice_id: int | None,
    invoice_discount_rial: int,
    direct_cost_rial: int,
    refunded_direct_cost_rial: int,
    description: str,
    computed_lines: Sequence[dict[str, Any]],
    warehouse_id: int | None = None,
    shipping: dict | None = None,
) -> str:
    payload = {
        # Review 2026-12-13: the warehouse moves stock, so the same key with
        # another warehouse is other content; shipping is printed on the doc.
        "warehouse_id": warehouse_id,
        "shipping": shipping or {},
        "business_id": business_id,
        "invoice_type": invoice_type,
        "effective_date": effective_date.isoformat(),
        "party_id": party_id,
        "reference_invoice_id": reference_invoice_id,
        "invoice_discount_rial": invoice_discount_rial,
        "direct_cost_rial": direct_cost_rial,
        "refunded_direct_cost_rial": refunded_direct_cost_rial,
        "description": description.strip(),
        "lines": [
            {
                "item_id": cl["item"].id if cl["item"] else None,
                "expense_account_id": cl["expense_account"].id if cl["expense_account"] else None,
                "reference_line_id": cl["reference_line"].id if cl.get("reference_line") else None,
                "qty_milli": cl["qty_milli"],
                "unit_price_rial": cl["unit_price_rial"],
                "line_discount_rial": cl["line_discount_rial"],
                "net_amount_rial": cl["net_amount_rial"],
                **(
                    {"unit_name": cl["unit_name"], "qty_in_unit_milli": cl["qty_in_unit_milli"]}
                    if cl.get("factor_milli", 1000) != 1000
                    else {}
                ),
            }
            for cl in computed_lines
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _invoice_warehouse(business: Business, warehouse: Warehouse | None, reference_invoice: Invoice | None) -> Warehouse:
    """Batch 5-C3: the chosen warehouse; a return goes back to its invoice's warehouse; else the default."""
    if warehouse is not None:
        if warehouse.business_id != business.id or not warehouse.is_active:
            raise ValidationError("انبار انتخاب‌شده پیدا نشد یا غیرفعال است.")
        return warehouse
    if reference_invoice is not None and getattr(reference_invoice, "warehouse_id", None):
        return reference_invoice.warehouse
    return ensure_default_warehouse(business)


def create_draft_invoice(
    *,
    business: Business,
    invoice_type: str,
    effective_date: datetime.date,
    party: Party | int,
    lines: Iterable[InvoiceLineInput | dict],
    actor: User,
    warehouse: Warehouse | None = None,
    reference_invoice: Invoice | None = None,
    invoice_discount_rial: int = 0,
    direct_cost_rial: int = 0,
    refunded_direct_cost_rial: int = 0,
    description: str = "",
    shipping: dict | None = None,
    ip_address: str | None = None,
) -> Invoice:
    """Create a draft Invoice (no number, no stock mutation, no idempotency consumption)."""
    require_business_permission(
        actor,
        business,
        PERM_POST_DOCUMENT,
        resource_type="Invoice",
        ip_address=ip_address,
        action_label="create_draft_invoice",
    )

    party_obj = _resolve_party(business, party)
    if party_obj is None:
        raise ValidationError("شخص یافت نشد.")

    wh = _invoice_warehouse(business, warehouse, reference_invoice)
    fy = FiscalYear.objects.filter(
        business=business, start_date__lte=effective_date, end_date__gte=effective_date
    ).first()
    if fy is None:
        raise ValidationError("سال مالی متناظر با تاریخ فاکتور یافت نشد.")

    coerced = [_coerce_line(l) for l in lines]
    plan = _compute_invoice_plan(
        business=business,
        invoice_type=invoice_type,
        effective_date=effective_date,
        party=party_obj,
        lines=coerced,
        invoice_discount_rial=invoice_discount_rial,
        direct_cost_rial=direct_cost_rial,
        refunded_direct_cost_rial=refunded_direct_cost_rial,
        reference_invoice=reference_invoice,
    )

    with transaction.atomic():
        inv = Invoice.objects.create(
            business=business,
            fiscal_year=fy,
            warehouse=wh,
            invoice_type=invoice_type,
            status=Invoice.STATUS_DRAFT,
            number=None,
            effective_date=effective_date,
            party=party_obj,
            party_snapshot={
                "id": party_obj.id,
                "name": party_obj.name,
                "phone": party_obj.phone,
            },
            reference_invoice=reference_invoice,
            invoice_discount_rial=invoice_discount_rial,
            direct_cost_rial=direct_cost_rial,
            refunded_direct_cost_rial=refunded_direct_cost_rial,
            gross_total_rial=plan["gross_total_rial"],
            tax_total_rial=plan.get("tax_total_rial", 0),
            net_total_rial=plan["net_total_rial"],
            description=(description or "").strip(),
            shipping=dict(shipping or {}),
            created_by=actor,
        )
        InvoiceLine.objects.bulk_create(
            [
                InvoiceLine(
                    invoice=inv,
                    line_no=cl["line_no"],
                    item=cl["item"],
                    item_snapshot=cl["item_snapshot"],
                    tax_label_snapshot=cl.get("tax_label_snapshot", Item.TAX_UNKNOWN),
                    tax_rate_percent_snapshot=cl.get("tax_rate_percent_snapshot", 0),
                    tax_amount_rial=cl.get("tax_amount_rial", 0),
                    expense_account=cl["expense_account"],
                    qty_milli=cl["qty_milli"],
                    unit_price_rial=cl["unit_price_rial"],
                    **_unit_fields(cl),
                    gross_amount_rial=cl["gross_amount_rial"],
                    line_discount_rial=cl["line_discount_rial"],
                    allocated_invoice_discount_rial=cl["allocated_invoice_discount_rial"],
                    allocated_direct_cost_rial=cl["allocated_direct_cost_rial"],
                    net_amount_rial=cl["net_amount_rial"],
                    reference_line=cl.get("reference_line"),
                    description=cl["description"],
                )
                for cl in plan["computed_lines"]
            ]
        )
    return inv


def preflight_invoice(
    *,
    business: Business,
    invoice: Invoice | None = None,
    invoice_type: str | None = None,
    effective_date: datetime.date | None = None,
    party: Party | int | None = None,
    lines: Iterable[InvoiceLineInput | dict] | None = None,
    invoice_discount_rial: int = 0,
    direct_cost_rial: int = 0,
    refunded_direct_cost_rial: int = 0,
    reference_invoice: Invoice | None = None,
    warehouse: Warehouse | None = None,
) -> dict[str, Any]:
    """Read-only preflight check (NEVER consumes idempotency_key or mutates state)."""
    if invoice is not None:
        invoice_type = invoice.invoice_type
        effective_date = invoice.effective_date
        party = invoice.party
        invoice_discount_rial = invoice.invoice_discount_rial
        direct_cost_rial = invoice.direct_cost_rial
        refunded_direct_cost_rial = invoice.refunded_direct_cost_rial
        reference_invoice = invoice.reference_invoice
        wh = invoice.warehouse or ensure_default_warehouse(business)
        line_inputs = [
            _stored_line_input(ln)
            for ln in invoice.lines.select_related("item", "expense_account", "reference_line").order_by("line_no", "id")
        ]
    else:
        wh = _invoice_warehouse(business, warehouse, reference_invoice)
        party = _resolve_party(business, party) if party is not None else None
        line_inputs = [_coerce_line(l) for l in (lines or [])]

    warnings: list[str] = []
    blocking_errors: list[str] = []

    if party is None or effective_date is None or not invoice_type:
        return {
            "can_post": False,
            "requires_confirm": False,
            "warnings": [],
            "blocking_errors": ["اطلاعات فاکتور ناقص است."],
            "summary": {},
        }

    if business.lock_date is not None and effective_date <= business.lock_date:
        blocking_errors.append("تاریخ فاکتور در بازه قفل‌شده قرار دارد.")

    fy = FiscalYear.objects.filter(
        business=business, start_date__lte=effective_date, end_date__gte=effective_date
    ).first()
    if fy is None or fy.status != FiscalYear.STATUS_OPEN:
        blocking_errors.append("سال مالی باز متناظر با تاریخ فاکتور یافت نشد.")

    try:
        plan = _compute_invoice_plan(
            business=business,
            invoice_type=invoice_type,
            effective_date=effective_date,
            party=party,
            lines=line_inputs,
            invoice_discount_rial=invoice_discount_rial,
            direct_cost_rial=direct_cost_rial,
            refunded_direct_cost_rial=refunded_direct_cost_rial,
            reference_invoice=reference_invoice,
        )
    except ValidationError as exc:
        blocking_errors.append(exc.message if hasattr(exc, "message") else str(exc))
        return {
            "can_post": False,
            "requires_confirm": False,
            "warnings": warnings,
            "blocking_errors": blocking_errors,
            "summary": {},
        }

    # Check stock floor & negative stock availability per goods item (aggregate qty if repeated)
    goods_qty_by_item: dict[int, tuple[Item, int]] = {}
    for cl in plan["computed_lines"]:
        it = cl["item"]
        if it is not None and it.item_type == Item.TYPE_GOODS:
            prev_qty = goods_qty_by_item[it.id][1] if it.id in goods_qty_by_item else 0
            goods_qty_by_item[it.id] = (it, prev_qty + cl["qty_milli"])

    for item_id, (it, req_qty) in goods_qty_by_item.items():
        try:
            check_backdated_stock_floor(
                business=business, item=it, effective_date=effective_date,
                warehouse_id=wh.id,
            )
        except ValidationError as exc:
            blocking_errors.append(exc.message if hasattr(exc, "message") else str(exc))

        if invoice_type in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE_RETURN):
            bal = StockBalance.objects.filter(
                business=business, item=it, warehouse=wh
            ).first()
            if bal is not None:
                if invoice_type == Invoice.TYPE_PURCHASE_RETURN:
                    if bal.qty_milli < req_qty:
                        blocking_errors.append(
                            f"موجودی کالای «{it.name}» برای برگشت خرید کافی نیست."
                        )
                else:
                    _, has_neg, msg = preview_outbound_cost(
                        bal=bal, item=it, qty_milli=req_qty
                    )
                    if has_neg and msg:
                        if it.effective_negative_policy() == Item.NEG_BLOCK:
                            blocking_errors.append(msg)
                        else:
                            warnings.append(msg)

    # Review 2026-12-13: with VAT on, an item whose tax label is still
    # «نامشخص» is posted without VAT exactly like an exempt one; say so.
    if business.vat_enabled and invoice_type in (Invoice.TYPE_SALES, Invoice.TYPE_PURCHASE):
        unknown = sorted({
            cl["item"].name for cl in plan["computed_lines"]
            if cl["item"] is not None and cl.get("tax_label_snapshot") == Item.TAX_UNKNOWN
        })
        if unknown:
            warnings.append(
                "برچسب مالیاتی این کالاها مشخص نیست و بدون مالیات بر ارزش افزوده ثبت می‌شوند: "
                + "، ".join(unknown)
                + ". اگر مشمول‌اند، اول برچسبشان را در «کالاها و خدمات» درست کنید."
            )

    return {
        "can_post": len(blocking_errors) == 0,
        "requires_confirm": len(warnings) > 0,
        "warnings": warnings,
        "blocking_errors": blocking_errors,
        "summary": {
            "gross_total_rial": plan["gross_total_rial"],
            "net_total_rial": plan["net_total_rial"],
            "invoice_discount_rial": invoice_discount_rial,
            "direct_cost_rial": direct_cost_rial,
            "refunded_direct_cost_rial": refunded_direct_cost_rial,
        },
    }


def _same_warehouse_q(business: Business, warehouse_id: int | None) -> Q:
    """Invoices of that warehouse; old invoices without one belong to the default warehouse."""
    if warehouse_id is None:
        return Q()
    q = Q(invoice__warehouse_id=warehouse_id)
    default = Warehouse.objects.filter(business=business, is_default=True).values_list("pk", flat=True).first()
    if default == warehouse_id:
        q |= Q(invoice__warehouse__isnull=True)
    return q


def _apply_p17_to_provisional_sales_lines(
    *,
    business: Business,
    item: Item,
    source_movement: StockMovement,
    covered_qty_milli: int,
    p17_diff: int,
) -> None:
    """Fix-02: Record immutable ProvisionalCostSettlement rows FIFO without mutating sale InvoiceLine."""
    if covered_qty_milli <= 0 or p17_diff == 0:
        return
    prov_lines = list(
        InvoiceLine.objects.select_for_update()
        .filter(
            invoice__business=business,
            invoice__invoice_type=Invoice.TYPE_SALES,
            invoice__status=Invoice.STATUS_POSTED,
            item=item,
            is_provisional_cost=True,
            provisional_uncovered_qty_milli__gt=0,
        )
        # Review 2026-12-14 (M-H25): stock (and its shortfall) is per
        # warehouse, so only sales from the warehouse this stock came into.
        .filter(_same_warehouse_q(business, source_movement.warehouse_id))
        .order_by("invoice__effective_date", "invoice__id", "id")
    )
    rem_qty = covered_qty_milli
    rem_diff = p17_diff
    for pl in prov_lines:
        if rem_qty <= 0:
            break
        uncovered = pl.remaining_uncovered_qty_milli
        if uncovered <= 0:
            continue
        take = min(rem_qty, uncovered)
        if take == rem_qty:
            diff_share = rem_diff
        else:
            diff_share = round_half_up_abs(Fraction(p17_diff * take, covered_qty_milli))
        ProvisionalCostSettlement.objects.create(
            business=business,
            sale_line=pl,
            source_movement=source_movement,
            qty_milli=take,
            diff_rial=diff_share,
            status=ProvisionalCostSettlement.STATUS_ACTIVE,
        )
        rem_qty -= take
        rem_diff -= diff_share


def post_invoice(
    *,
    business: Business,
    actor: User,
    draft_invoice: Invoice | None = None,
    invoice_type: str | None = None,
    effective_date: datetime.date | None = None,
    party: Party | int | None = None,
    lines: Iterable[InvoiceLineInput | dict] | None = None,
    warehouse: Warehouse | None = None,
    reference_invoice: Invoice | None = None,
    invoice_discount_rial: int = 0,
    direct_cost_rial: int = 0,
    refunded_direct_cost_rial: int = 0,
    description: str = "",
    idempotency_key: str | None = None,
    confirm_warnings: bool = False,
    ip_address: str | None = None,
    shipping: dict | None = None,
    replaces: Invoice | None = None,
) -> Invoice:
    """Validate, lock stock/counters in global order, post Invoice + StockMovements + JournalEntry.

    shipping (driver, vehicle, destination…) and replaces (the invoice this one corrects, see
    apps/commerce/editing.py) are informational and never affect amounts or postings.
    """
    require_business_permission(
        actor,
        business,
        PERM_POST_DOCUMENT,
        resource_type="Invoice",
        resource_id=str(draft_invoice.pk) if draft_invoice else "",
        ip_address=ip_address,
        action_label="post_invoice",
    )

    if draft_invoice is not None:
        if draft_invoice.business_id != business.id:
            raise ValidationError("فاکتور متعلق به این کسب‌وکار نیست.")
        if draft_invoice.status != Invoice.STATUS_DRAFT:
            raise ValidationError("فقط فاکتور پیش‌نویس را می‌توان قطعی ثبت کرد.")
        invoice_type = draft_invoice.invoice_type
        effective_date = draft_invoice.effective_date
        party_obj = draft_invoice.party
        wh = draft_invoice.warehouse or ensure_default_warehouse(business)
        reference_invoice = draft_invoice.reference_invoice
        invoice_discount_rial = draft_invoice.invoice_discount_rial
        direct_cost_rial = draft_invoice.direct_cost_rial
        refunded_direct_cost_rial = draft_invoice.refunded_direct_cost_rial
        description = draft_invoice.description
        line_inputs = [
            _stored_line_input(ln)
            for ln in draft_invoice.lines.select_related("item", "expense_account", "reference_line").order_by("line_no", "id")
        ]
    else:
        if not invoice_type or effective_date is None or party is None:
            raise ValidationError("نوع فاکتور، تاریخ مؤثر و انتخاب شخص الزامی هستند.")
        party_obj = _resolve_party(business, party)
        if party_obj is None:
            raise ValidationError("شخص یافت نشد.")
        wh = _invoice_warehouse(business, warehouse, reference_invoice)
        line_inputs = [_coerce_line(l) for l in (lines or [])]

    # Discount permission & operator discount cap check
    has_discount = invoice_discount_rial > 0 or any(l.line_discount_rial > 0 for l in line_inputs)
    if has_discount:
        require_business_permission(
            actor,
            business,
            PERM_APPLY_DISCOUNT,
            resource_type="Invoice",
            ip_address=ip_address,
            action_label="apply_invoice_discount",
        )

    clean_idem = (idempotency_key or "").strip() or None

    # Review 2026-12-13: a return re-sent with the same key (double click,
    # browser back) is matched on what the user entered, before the amounts
    # are recomputed — after the first return the cumulative discount slice
    # and the returnable quantity have moved, so recomputing gave a false
    # «same key, different content» or «more than remaining» error.
    if clean_idem is not None and invoice_type in (Invoice.TYPE_SALES_RETURN, Invoice.TYPE_PURCHASE_RETURN):
        prior = Invoice.objects.filter(business=business, idempotency_key=clean_idem).first()
        if prior is not None and prior.status in (Invoice.STATUS_POSTED, Invoice.STATUS_REVERSED):
            def _ref_id(v):
                return getattr(v, "pk", v)
            wanted = sorted(
                (_ref_id(li.item), _ref_id(li.reference_line), int(li.qty_milli)) for li in line_inputs
            )
            stored = sorted(prior.lines.values_list("item_id", "reference_line_id", "qty_milli"))
            if (
                prior.invoice_type == invoice_type
                and prior.party_id == party_obj.id
                and prior.effective_date == effective_date
                and prior.reference_invoice_id == (reference_invoice.id if reference_invoice else None)
                and wanted == stored
            ):
                return prior
            raise ValidationError("کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.")

    try:
        if business.lock_date is not None and effective_date <= business.lock_date:
            raise ValidationError("تاریخ فاکتور در بازه قفل‌شده قرار دارد.")

        fy = FiscalYear.objects.filter(
            business=business, start_date__lte=effective_date, end_date__gte=effective_date
        ).first()
        if fy is None or fy.status != FiscalYear.STATUS_OPEN:
            raise ValidationError("سال مالی باز متناظر با تاریخ فاکتور یافت نشد.")

        plan = _compute_invoice_plan(
            business=business,
            invoice_type=invoice_type,
            effective_date=effective_date,
            party=party_obj,
            lines=line_inputs,
            invoice_discount_rial=invoice_discount_rial,
            direct_cost_rial=direct_cost_rial,
            refunded_direct_cost_rial=refunded_direct_cost_rial,
            reference_invoice=reference_invoice,
        )

        # Operator discount cap enforcement (Section 16)
        if (
            has_discount
            and business.operator_discount_cap_pct is not None
            and not has_business_permission(actor, business, PERM_MANAGE_SETTINGS)
            and plan["gross_total_rial"] > 0
        ):
            total_disc = invoice_discount_rial + sum(
                cl["line_discount_rial"] for cl in plan["computed_lines"]
            )
            if total_disc * 100 > plan["gross_total_rial"] * business.operator_discount_cap_pct:
                raise ValidationError(
                    f"تخفیف از سقف مجاز اپراتور ({business.operator_discount_cap_pct}٪) بیشتر است."
                )

        payload_hash = _compute_invoice_payload_hash(
            business_id=business.id,
            invoice_type=invoice_type,
            effective_date=effective_date,
            party_id=party_obj.id,
            reference_invoice_id=reference_invoice.id if reference_invoice else None,
            invoice_discount_rial=invoice_discount_rial,
            direct_cost_rial=direct_cost_rial,
            refunded_direct_cost_rial=refunded_direct_cost_rial,
            description=description,
            computed_lines=plan["computed_lines"],
            warehouse_id=wh.id,
            shipping=shipping,
        )

        if clean_idem is not None:
            existing = Invoice.objects.filter(
                business=business, idempotency_key=clean_idem
            ).first()
            if existing is not None:
                if existing.payload_hash == payload_hash and existing.status in (
                    Invoice.STATUS_POSTED,
                    Invoice.STATUS_REVERSED,
                ):
                    return existing
                raise ValidationError("کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.")

        goods_items = [
            cl["item"]
            for cl in plan["computed_lines"]
            if cl["item"] is not None and cl["item"].item_type == Item.TYPE_GOODS
        ]

        with transaction.atomic():
            slot, is_dup = acquire_idempotency_slot(business, clean_idem, payload_hash)
            if is_dup and slot is not None and slot.result_id is not None:
                return Invoice.objects.get(business=business, pk=slot.result_id)

            mark_party_role(
                party_obj,
                customer=invoice_type in (Invoice.TYPE_SALES, Invoice.TYPE_SALES_RETURN),
                vendor=invoice_type in (Invoice.TYPE_PURCHASE, Invoice.TYPE_PURCHASE_RETURN),
            )

            inv_ids_to_lock = []
            if reference_invoice is not None:
                inv_ids_to_lock.append(reference_invoice.id)
            if draft_invoice is not None:
                inv_ids_to_lock.append(draft_invoice.id)

            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=fy.id,
                stock_items=[(it.id, wh.id) for it in goods_items],
                party_ids=[party_obj.id],
                invoice_ids=inv_ids_to_lock,
            )

            # Fix-11: Re-check lock_date, FY status, and return plan AFTER acquiring locks
            locked_biz = Business.objects.get(pk=business.id)
            if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
                raise ValidationError("تاریخ فاکتور در بازه قفل‌شده قرار دارد.")
            locked_fy = FiscalYear.objects.get(pk=fy.id)
            if locked_fy.status != FiscalYear.STATUS_OPEN:
                raise ValidationError("سال مالی باز متناظر با تاریخ فاکتور یافت نشد.")
            locked_ref = None
            if reference_invoice is not None:
                locked_ref = Invoice.objects.get(pk=reference_invoice.id)
                if locked_ref.status != Invoice.STATUS_POSTED:
                    raise ValidationError("فاکتور مرجع باید در وضعیت قطعی باشد.")
            # Review 2026-12-14 (M-H26): rebuild the plan under the locks for
            # every invoice (party/item active, accounts, tax labels and rates
            # may have changed since the first build) and refuse if the
            # content would now differ from what was reviewed.
            party_obj = Party.objects.get(pk=party_obj.pk)
            plan = _compute_invoice_plan(
                business=locked_biz,
                invoice_type=invoice_type,
                effective_date=effective_date,
                party=party_obj,
                lines=line_inputs,
                invoice_discount_rial=invoice_discount_rial,
                direct_cost_rial=direct_cost_rial,
                refunded_direct_cost_rial=refunded_direct_cost_rial,
                reference_invoice=locked_ref,
            )
            if reference_invoice is None and _compute_invoice_payload_hash(
                business_id=business.id,
                invoice_type=invoice_type,
                effective_date=effective_date,
                party_id=party_obj.id,
                reference_invoice_id=None,
                invoice_discount_rial=invoice_discount_rial,
                direct_cost_rial=direct_cost_rial,
                refunded_direct_cost_rial=refunded_direct_cost_rial,
                description=description,
                computed_lines=plan["computed_lines"],
                warehouse_id=wh.id,
                shipping=shipping,
            ) != payload_hash:
                raise ValidationError(
                    "در همین لحظه اطلاعات کالا یا شخص عوض شد. فاکتور را دوباره بازبینی و ثبت کنید."
                )

            # Step 3a (Section 5.2): Lock StockBalance rows in ascending item_id order
            bal_map = lock_stock_balances_for_items(
                business=business, warehouse=wh, items=goods_items
            )

            if draft_invoice is not None:
                inv = Invoice.objects.select_for_update().get(pk=draft_invoice.pk)
                if inv.status != Invoice.STATUS_DRAFT:
                    raise ValidationError("فقط فاکتور پیش‌نویس را می‌توان قطعی ثبت کرد.")
                inv.fiscal_year = fy
                inv.warehouse = wh
                inv.party = party_obj
                inv.party_snapshot = {
                    "id": party_obj.id,
                    "name": party_obj.name,
                    "phone": party_obj.phone,
                }
                inv.gross_total_rial = plan["gross_total_rial"]
                inv.tax_total_rial = plan.get("tax_total_rial", 0)
                inv.net_total_rial = plan["net_total_rial"]
                inv.idempotency_key = clean_idem
                inv.payload_hash = payload_hash
                inv.save()
                InvoiceLine.objects.filter(invoice=inv).delete()
            else:
                inv = Invoice.objects.create(
                    business=business,
                    fiscal_year=fy,
                    warehouse=wh,
                    invoice_type=invoice_type,
                    status=Invoice.STATUS_DRAFT,
                    number=None,
                    effective_date=effective_date,
                    party=party_obj,
                    party_snapshot={
                        "id": party_obj.id,
                        "name": party_obj.name,
                        "phone": party_obj.phone,
                    },
                    reference_invoice=reference_invoice,
                    invoice_discount_rial=invoice_discount_rial,
                    direct_cost_rial=direct_cost_rial,
                    refunded_direct_cost_rial=refunded_direct_cost_rial,
                    gross_total_rial=plan["gross_total_rial"],
                    tax_total_rial=plan.get("tax_total_rial", 0),
                    net_total_rial=plan["net_total_rial"],
                    description=(description or "").strip(),
                    shipping=dict(shipping or {}),
                    replaces=replaces,
                    idempotency_key=clean_idem,
                    payload_hash=payload_hash,
                    created_by=actor,
                )

            journal_lines: list[JournalLineInput] = []
            total_cost = 0
            any_provisional = False

            if invoice_type == Invoice.TYPE_SALES:
                total_disc = invoice_discount_rial + sum(
                    cl["line_discount_rial"] for cl in plan["computed_lines"]
                )
                if plan["net_total_rial"] > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="1104",
                            debit=plan["net_total_rial"],
                            description=f"فروش به {party_obj.name}",
                            dimension_type="party",
                            dimension_id=party_obj.id,
                            rule_code="P-01",
                        )
                    )
                if total_disc > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="4103",
                            debit=total_disc,
                            description="تخفیف فروش",
                            rule_code="P-01",
                        )
                    )

                if plan.get("tax_total_rial", 0) > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="2104",
                            credit=plan["tax_total_rial"],
                            description="مالیات بر ارزش افزودهٔ فروش",
                            rule_code="P-01",
                        )
                    )

                for cl in plan["computed_lines"]:
                    it = cl["item"]
                    rev_code = cl["item_snapshot"]["revenue_account_code"]
                    rule = "P-01" if it.item_type == Item.TYPE_GOODS else "P-02"
                    if cl["gross_amount_rial"] > 0:
                        journal_lines.append(
                            JournalLineInput(
                                account=rev_code,
                                credit=cl["gross_amount_rial"],
                                description=it.name,
                                rule_code=rule,
                            )
                        )

                    line_obj = InvoiceLine.objects.create(
                        invoice=inv,
                        line_no=cl["line_no"],
                        item=it,
                        item_snapshot=cl["item_snapshot"],
                    tax_label_snapshot=cl.get("tax_label_snapshot", Item.TAX_UNKNOWN),
                    tax_rate_percent_snapshot=cl.get("tax_rate_percent_snapshot", 0),
                    tax_amount_rial=cl.get("tax_amount_rial", 0),
                        qty_milli=cl["qty_milli"],
                        unit_price_rial=cl["unit_price_rial"],
                        **_unit_fields(cl),
                        gross_amount_rial=cl["gross_amount_rial"],
                        line_discount_rial=cl["line_discount_rial"],
                        allocated_invoice_discount_rial=cl["allocated_invoice_discount_rial"],
                        net_amount_rial=cl["net_amount_rial"],
                        description=cl["description"],
                    )

                    if it.item_type == Item.TYPE_GOODS:
                        bal = bal_map[it.id]
                        if bal.qty_milli < cl["qty_milli"] and it.effective_negative_policy() == Item.NEG_ALLOW:
                            if not confirm_warnings:
                                raise ValidationError(
                                    f"موجودی کالای «{it.name}» منفی می‌شود؛ تایید کاربر برای ثبت با بهای موقت الزامی است."
                                )
                        prev_uncovered = bal.uncovered_negative_qty_milli
                        out_res = record_outbound_stock(
                            bal=bal,
                            item=it,
                            warehouse=wh,
                            effective_date=effective_date,
                            qty_milli=cl["qty_milli"],
                            source_type=SRC_INVOICE_SALES,
                            source_id=inv.id,
                            source_line_id=line_obj.id,
                            movement_type=StockMovement.TYPE_PRIMARY,
                            primary_debit_account="5101",
                            primary_rule_code="P-01",
                            primary_description=f"بهای تمام‌شده {it.name}",
                        )
                        added_uncovered = max(0, bal.uncovered_negative_qty_milli - prev_uncovered)
                        line_obj.total_cost_rial = out_res.cost_rial
                        line_obj.is_provisional_cost = out_res.is_provisional
                        line_obj.provisional_uncovered_qty_milli = added_uncovered
                        line_obj.save(
                            update_fields=[
                                "total_cost_rial",
                                "is_provisional_cost",
                                "provisional_uncovered_qty_milli",
                            ]
                        )
                        total_cost += out_res.cost_rial
                        any_provisional = any_provisional or out_res.is_provisional
                        journal_lines.extend(out_res.journal_lines())

                primary_rule = "P-01" if goods_items else "P-02"

            elif invoice_type == Invoice.TYPE_PURCHASE:
                for cl in plan["computed_lines"]:
                    it = cl["item"]
                    exp_acc = cl["expense_account"]
                    is_goods = it is not None and it.item_type == Item.TYPE_GOODS
                    cap_cost = (
                        cl["net_amount_rial"] + cl["allocated_direct_cost_rial"]
                        if is_goods
                        else 0
                    )

                    line_obj = InvoiceLine.objects.create(
                        invoice=inv,
                        line_no=cl["line_no"],
                        item=it,
                        item_snapshot=cl["item_snapshot"],
                    tax_label_snapshot=cl.get("tax_label_snapshot", Item.TAX_UNKNOWN),
                    tax_rate_percent_snapshot=cl.get("tax_rate_percent_snapshot", 0),
                    tax_amount_rial=cl.get("tax_amount_rial", 0),
                        expense_account=exp_acc,
                        qty_milli=cl["qty_milli"],
                        unit_price_rial=cl["unit_price_rial"],
                        **_unit_fields(cl),
                        gross_amount_rial=cl["gross_amount_rial"],
                        line_discount_rial=cl["line_discount_rial"],
                        allocated_invoice_discount_rial=cl["allocated_invoice_discount_rial"],
                        allocated_direct_cost_rial=cl["allocated_direct_cost_rial"],
                        net_amount_rial=cl["net_amount_rial"],
                        total_cost_rial=cap_cost,
                        description=cl["description"],
                    )

                    if is_goods:
                        bal = bal_map[it.id]
                        in_res = record_inbound_stock(
                            bal=bal,
                            item=it,
                            warehouse=wh,
                            effective_date=effective_date,
                            qty_milli=cl["qty_milli"],
                            value_rial=cap_cost,
                            source_type=SRC_INVOICE_PURCHASE,
                            source_id=inv.id,
                            source_line_id=line_obj.id,
                            movement_type=StockMovement.TYPE_PRIMARY,
                            is_sales_return=False,
                            update_last_purchase_cost=True,
                        )
                        if cap_cost > 0:
                            journal_lines.append(
                                JournalLineInput(
                                    account="1106",
                                    debit=cap_cost,
                                    description=f"خرید {it.name}",
                                    dimension_type="item",
                                    dimension_id=it.id,
                                    rule_code="P-05",
                                )
                            )
                        if in_res.covered_qty_milli > 0:
                            _apply_p17_to_provisional_sales_lines(
                                business=business,
                                item=it,
                                source_movement=in_res.reval_movement or in_res.movement,
                                covered_qty_milli=in_res.covered_qty_milli,
                                p17_diff=in_res.p17_diff,
                            )
                            journal_lines.extend(in_res.p17_journal_lines)
                        total_cost += cap_cost
                    else:
                        if cl["net_amount_rial"] > 0:
                            journal_lines.append(
                                JournalLineInput(
                                    account=exp_acc,
                                    debit=cl["net_amount_rial"],
                                    description=cl["description"] or exp_acc.name,
                                    rule_code="P-06",
                                )
                            )

                if plan.get("tax_total_rial", 0) > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="1108",
                            debit=plan["tax_total_rial"],
                            description="اعتبار مالیات بر ارزش افزودهٔ خرید",
                            rule_code="P-05" if goods_items else "P-06",
                        )
                    )
                if plan["net_total_rial"] > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="2101",
                            credit=plan["net_total_rial"],
                            description=f"خرید از {party_obj.name}",
                            dimension_type="party",
                            dimension_id=party_obj.id,
                            rule_code="P-05" if goods_items else "P-06",
                        )
                    )
                primary_rule = "P-05" if goods_items else "P-06"

            elif invoice_type == Invoice.TYPE_SALES_RETURN:
                if plan["net_total_rial"] > 0:
                    journal_lines.extend(
                        [
                            JournalLineInput(
                                account="4103",
                                debit=plan["net_total_rial"] - plan.get("tax_total_rial", 0),
                                description=f"برگشت از فروش {party_obj.name}",
                                rule_code="P-04",
                            ),
                            JournalLineInput(
                                account="1104",
                                credit=plan["net_total_rial"],
                                description=f"برگشت از فروش {party_obj.name}",
                                dimension_type="party",
                                dimension_id=party_obj.id,
                                rule_code="P-04",
                            ),
                        ]
                    )

                if plan.get("tax_total_rial", 0) > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="2104",
                            debit=plan["tax_total_rial"],
                            description="برگشت مالیات بر ارزش افزودهٔ فروش",
                            rule_code="P-04",
                        )
                    )

                for cl in plan["computed_lines"]:
                    it = cl["item"]
                    ret_cost = cl["returned_cost_rial"]
                    line_obj = InvoiceLine.objects.create(
                        invoice=inv,
                        line_no=cl["line_no"],
                        item=it,
                        item_snapshot=cl["item_snapshot"],
                    tax_label_snapshot=cl.get("tax_label_snapshot", Item.TAX_UNKNOWN),
                    tax_rate_percent_snapshot=cl.get("tax_rate_percent_snapshot", 0),
                    tax_amount_rial=cl.get("tax_amount_rial", 0),
                        expense_account=cl["expense_account"],
                        qty_milli=cl["qty_milli"],
                        unit_price_rial=cl["unit_price_rial"],
                        **_unit_fields(cl),
                        gross_amount_rial=cl["net_amount_rial"],
                        net_amount_rial=cl["net_amount_rial"],
                        total_cost_rial=ret_cost,
                        reference_line=cl["reference_line"],
                        description=cl["description"],
                    )
                    if it is not None and it.item_type == Item.TYPE_GOODS:
                        bal = bal_map[it.id]
                        in_res = record_inbound_stock(
                            bal=bal,
                            item=it,
                            warehouse=wh,
                            effective_date=effective_date,
                            qty_milli=cl["qty_milli"],
                            value_rial=ret_cost,
                            source_type=SRC_INVOICE_SALES_RETURN,
                            source_id=inv.id,
                            source_line_id=line_obj.id,
                            movement_type=StockMovement.TYPE_PRIMARY,
                            is_sales_return=True,
                        )
                        eff_cost = in_res.effective_value_rial
                        if eff_cost != ret_cost:
                            line_obj.total_cost_rial = eff_cost
                            line_obj.save(update_fields=["total_cost_rial"])
                        if in_res.covered_qty_milli > 0 and cl["reference_line"] is not None:
                            ref_ln = cl["reference_line"]
                            consume_qty = min(
                                in_res.covered_qty_milli,
                                ref_ln.remaining_uncovered_qty_milli,
                            )
                            if consume_qty > 0:
                                ProvisionalCostSettlement.objects.create(
                                    business=business,
                                    sale_line=ref_ln,
                                    source_movement=in_res.movement,
                                    kind=ProvisionalCostSettlement.KIND_RETURNED,
                                    qty_milli=consume_qty,
                                    diff_rial=0,
                                    status=ProvisionalCostSettlement.STATUS_ACTIVE,
                                )
                        total_cost += eff_cost
                        if eff_cost > 0:
                            journal_lines.extend(
                                [
                                    JournalLineInput(
                                        account="1106",
                                        debit=eff_cost,
                                        description=f"برگشت فروش {it.name}",
                                        dimension_type="item",
                                        dimension_id=it.id,
                                        rule_code="P-04",
                                    ),
                                    JournalLineInput(
                                        account="5101",
                                        credit=eff_cost,
                                        description=f"برگشت بهای {it.name}",
                                        rule_code="P-04",
                                    ),
                                ]
                            )
                primary_rule = "P-04"

            else:
                # Purchase Return (P-07)
                if plan["net_total_rial"] > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="2101",
                            debit=plan["net_total_rial"],
                            description=f"برگشت خرید از {party_obj.name}",
                            dimension_type="party",
                            dimension_id=party_obj.id,
                            rule_code="P-07",
                        )
                    )
                unrefunded_dc = plan["total_direct_cost_share"] - refunded_direct_cost_rial
                if unrefunded_dc > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="6104",
                            debit=unrefunded_dc,
                            description="سهم کرایه مستردنشده برگشت خرید",
                            rule_code="P-07",
                        )
                    )

                if plan.get("tax_total_rial", 0) > 0:
                    journal_lines.append(
                        JournalLineInput(
                            account="1108",
                            credit=plan["tax_total_rial"],
                            description="برگشت اعتبار مالیات بر ارزش افزودهٔ خرید",
                            rule_code="P-07",
                        )
                    )

                for cl in plan["computed_lines"]:
                    it = cl["item"]
                    ret_cap = cl["returned_cost_rial"]
                    line_obj = InvoiceLine.objects.create(
                        invoice=inv,
                        line_no=cl["line_no"],
                        item=it,
                        item_snapshot=cl["item_snapshot"],
                    tax_label_snapshot=cl.get("tax_label_snapshot", Item.TAX_UNKNOWN),
                    tax_rate_percent_snapshot=cl.get("tax_rate_percent_snapshot", 0),
                    tax_amount_rial=cl.get("tax_amount_rial", 0),
                        expense_account=cl["expense_account"],
                        qty_milli=cl["qty_milli"],
                        unit_price_rial=cl["unit_price_rial"],
                        **_unit_fields(cl),
                        gross_amount_rial=cl["net_amount_rial"],
                        allocated_direct_cost_rial=cl["allocated_direct_cost_rial"],
                        net_amount_rial=cl["net_amount_rial"],
                        total_cost_rial=ret_cap,
                        reference_line=cl["reference_line"],
                        description=cl["description"],
                    )
                    if it is not None and it.item_type == Item.TYPE_GOODS:
                        bal = bal_map[it.id]
                        out_res = record_outbound_stock(
                            bal=bal,
                            item=it,
                            warehouse=wh,
                            effective_date=effective_date,
                            qty_milli=cl["qty_milli"],
                            source_type=SRC_INVOICE_PURCHASE_RETURN,
                            source_id=inv.id,
                            source_line_id=line_obj.id,
                            movement_type=StockMovement.TYPE_PRIMARY,
                            override_cost_rial=ret_cap,
                            force_block=True,
                        )
                        total_cost += ret_cap
                        if ret_cap > 0:
                            journal_lines.append(
                                JournalLineInput(
                                    account="1106",
                                    credit=ret_cap,
                                    description=f"برگشت خرید {it.name}",
                                    dimension_type="item",
                                    dimension_id=it.id,
                                    rule_code="P-07",
                                )
                            )
                        journal_lines.extend(out_res.journal_lines())
                    else:
                        if cl["net_amount_rial"] > 0:
                            journal_lines.append(
                                JournalLineInput(
                                    account=cl["expense_account"],
                                    credit=cl["net_amount_rial"],
                                    description=f"برگشت خدمت/هزینه",
                                    rule_code="P-07",
                                )
                            )
                primary_rule = "P-07"

            # Step 3c (Section 5.2): Allocate invoice number via DocumentCounter
            inv_number = DocumentCounter.next_number(
                business.id, f"invoice_{invoice_type}", fy.id
            )
            inv.number = inv_number
            inv.total_cost_rial = total_cost
            inv.is_provisional_cost = any_provisional

            je = post_journal_entry(
                business=business,
                effective_date=effective_date,
                description=inv.description or f"{inv.get_invoice_type_display()} شماره {inv_number} - {party_obj.name}",
                lines=journal_lines,
                actor=actor,
                fiscal_year=fy,
                source_type=f"invoice_{invoice_type}",
                source_id=inv.id,
                entry_role=JournalEntry.ROLE_PRIMARY,
                rule_code=primary_rule,
                is_manual=False,
                ip_address=ip_address,
            )

            inv.journal_entry = je
            inv.status = Invoice.STATUS_POSTED
            inv.posted_by = actor
            inv.posted_at = timezone.now()
            inv.save(
                update_fields=[
                    "number",
                    "total_cost_rial",
                    "is_provisional_cost",
                    "journal_entry",
                    "status",
                    "posted_by",
                    "posted_at",
                ]
            )
            if invoice_type in (Invoice.TYPE_SALES_RETURN, Invoice.TYPE_PURCHASE_RETURN):
                for hook in _POST_RETURN_HOOKS:
                    hook(inv, actor, ip_address)
            verify_source_parity(business, f"invoice_{invoice_type}", inv.id)
            complete_idempotency_slot(slot, "invoice", inv.id)

            record_audit_event(
                event_type="invoice_posted",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="Invoice",
                resource_id=str(inv.pk),
                flags=["negative_inventory"] if any_provisional else [],
                details={
                    "invoice_type": inv.invoice_type,
                    "number": inv.number,
                    "net_total_rial": inv.net_total_rial,
                    "journal_number": je.number,
                },
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="invoice_post_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="Invoice",
            resource_id=str(draft_invoice.pk) if draft_invoice else "",
            details={"invoice_type": invoice_type, "error": str(exc)},
            ip_address=ip_address,
        )
        raise

    return inv


def reverse_invoice(
    *,
    invoice: Invoice,
    effective_date: datetime.date,
    reason: str,
    actor: User,
    confirm_warnings: bool = False,
    ip_address: str | None = None,
) -> Invoice:
    """Reverse a posted Invoice atomically (blocks if posted returns exist; obeys D-08)."""
    business = invoice.business
    require_business_permission(
        actor,
        business,
        PERM_REVERSE_DOCUMENT,
        resource_type="Invoice",
        resource_id=str(invoice.pk),
        ip_address=ip_address,
        action_label="reverse_invoice",
    )

    clean_reason = (reason or "").strip()
    try:
        if not clean_reason:
            raise ValidationError("ذکر دلیل معکوس‌کردن فاکتور الزامی است.")

        with transaction.atomic():
            wh_init = invoice.warehouse or ensure_default_warehouse(business)
            init_lines = list(
                invoice.lines.select_related("item").order_by("line_no", "id")
            )
            init_goods = [
                ln.item
                for ln in init_lines
                if ln.item is not None and ln.item.item_type == Item.TYPE_GOODS
            ]
            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=invoice.fiscal_year_id,
                stock_items=[(it.id, wh_init.id) for it in init_goods],
                party_ids=[invoice.party_id],
                invoice_ids=[invoice.id],
            )

            locked_biz = Business.objects.get(pk=business.id)
            locked_inv = Invoice.objects.get(pk=invoice.pk)
            if locked_inv.status != Invoice.STATUS_POSTED:
                raise ValidationError("فقط فاکتور قطعی قابل معکوس‌کردن است.")
            if Invoice.objects.filter(
                reference_invoice=locked_inv, status=Invoice.STATUS_POSTED
            ).exists():
                raise ValidationError("ابتدا فاکتورهای برگشت متصل به این فاکتور را معکوس کنید.")
            for validator in _PRE_REVERSE_VALIDATORS:
                validator(locked_inv)
            if effective_date < locked_inv.effective_date:
                raise ValidationError("تاریخ معکوس نمی‌تواند پیش از تاریخ فاکتور باشد.")
            if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
                raise ValidationError("تاریخ معکوس در بازه قفل‌شده قرار دارد.")

            wh = locked_inv.warehouse or ensure_default_warehouse(business)
            lines = list(
                locked_inv.lines.select_related("item").order_by("line_no", "id")
            )
            goods_items = [
                ln.item
                for ln in lines
                if ln.item is not None and ln.item.item_type == Item.TYPE_GOODS
            ]
            bal_map = lock_stock_balances_for_items(
                business=business, warehouse=wh, items=goods_items
            )

            reverse_stock_movements_for_source(
                business=business,
                warehouse=wh,
                effective_date=effective_date,
                source_type=f"invoice_{locked_inv.invoice_type}",
                source_id=locked_inv.id,
                bal_map=bal_map,
                items=goods_items,
                confirm_warnings=confirm_warnings,
            )

            reverse_journal_entry(
                entry=locked_inv.journal_entry,
                effective_date=effective_date,
                reason=clean_reason,
                actor=actor,
                ip_address=ip_address,
                _domain_call=True,
            )

            ProvisionalCostSettlement.objects.filter(
                business=business,
                source_movement__source_type=f"invoice_{locked_inv.invoice_type}",
                source_movement__source_id=locked_inv.id,
                status=ProvisionalCostSettlement.STATUS_ACTIVE,
            ).update(status=ProvisionalCostSettlement.STATUS_REVERSED)

            locked_inv.status = Invoice.STATUS_REVERSED
            locked_inv.reversal_date = effective_date
            locked_inv.save(update_fields=["status", "reversal_date"])
            if locked_inv.invoice_type in (
                Invoice.TYPE_SALES_RETURN,
                Invoice.TYPE_PURCHASE_RETURN,
            ):
                for hook in _POST_RETURN_REVERSE_HOOKS:
                    hook(locked_inv, actor, clean_reason)
            verify_source_parity(business, f"invoice_{locked_inv.invoice_type}", locked_inv.id)

            record_audit_event(
                event_type="invoice_reversed",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="Invoice",
                resource_id=str(locked_inv.pk),
                details={
                    "invoice_type": locked_inv.invoice_type,
                    "number": locked_inv.number,
                    "reason": clean_reason,
                },
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="invoice_reverse_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="Invoice",
            resource_id=str(invoice.pk),
            details={"error": str(exc)},
            ip_address=ip_address,
        )
        raise

    invoice.refresh_from_db()
    return invoice


# ---------------------------------------------------------------- batch 3: document events
# Wrapped at module level so every caller (views, treasury, imports, future API) announces the
# document after commit; listeners live in their own modules (apps.core.events).
from apps.core.events import document_posted, document_voided, emits  # noqa: E402

post_invoice = emits(document_posted, "invoice")(post_invoice)
reverse_invoice = emits(document_voided, "invoice", doc_kwarg="invoice")(reverse_invoice)

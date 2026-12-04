"""Safe Staged CSV/XLSX Import Pipeline for Parties, Items, and Opening Balances (Section 15.2 & T-22)."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import re
from typing import Any

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from openpyxl import load_workbook

from apps.commerce.models import Party
from apps.commerce.services import create_party
from apps.core.models import AuditEvent, Business, User
from apps.core.permissions import PERM_ADD_ACCOUNT, PERM_MANUAL_JOURNAL
from apps.core.services import record_audit_event, require_business_permission
from apps.core.types import (
    jalali_to_gregorian,
    normalize_digits,
    parse_qty_milli,
    parse_rial,
    today_tehran,
)
from apps.inventory.models import Item, Warehouse
from apps.inventory.services import create_item, ensure_default_warehouse
from apps.ledger.models import Account
from apps.reporting.exporters import FORMULA_PREFIXES
from apps.reporting.models import ImportBatch
from apps.treasury.models import FinancialAccount, OpeningBatchLine
from apps.treasury.services import OpeningLineInput, post_opening_balance

HEADER_ALIASES: dict[str, dict[str, str]] = {
    ImportBatch.TYPE_PARTIES: {
        "name": "name",
        "نام": "name",
        "نام طرف حساب": "name",
        "نام طرف‌حساب": "name",
        "is_customer": "is_customer",
        "مشتری": "is_customer",
        "is_vendor": "is_vendor",
        "فروشنده": "is_vendor",
        "تامین کننده": "is_vendor",
        "تأمین‌کننده": "is_vendor",
        "phone": "phone",
        "تلفن": "phone",
        "شماره تماس": "phone",
        "group_name": "group_name",
        "گروه": "group_name",
        "payment_terms": "payment_terms",
        "شرایط پرداخت": "payment_terms",
    },
    ImportBatch.TYPE_ITEMS: {
        "item_type": "item_type",
        "type": "item_type",
        "نوع": "item_type",
        "code": "code",
        "کد": "code",
        "کد کالا": "code",
        "name": "name",
        "نام": "name",
        "نام کالا": "name",
        "base_unit": "base_unit",
        "واحد پایه": "base_unit",
        "واحد": "base_unit",
        "is_integer_only": "is_integer_only",
        "فقط صحیح": "is_integer_only",
        "صحیح": "is_integer_only",
        "default_sale_price": "default_sale_price",
        "sale_price": "default_sale_price",
        "قیمت فروش": "default_sale_price",
        "قیمت": "default_sale_price",
        "barcode": "barcode",
        "بارکد": "barcode",
        "revenue_account_code": "revenue_account_code",
        "حساب درآمد": "revenue_account_code",
        "alt_unit": "alt_unit",
        "واحد فرعی": "alt_unit",
        "alt_factor": "alt_factor",
        "ضریب تبدیل": "alt_factor",
    },
    ImportBatch.TYPE_OPENING_BALANCE: {
        "effective_date": "effective_date",
        "date": "effective_date",
        "تاریخ": "effective_date",
        "line_kind": "line_kind",
        "kind": "line_kind",
        "نوع ردیف": "line_kind",
        "نوع": "line_kind",
        "ref": "ref",
        "مرجع": "ref",
        "نام یا کد": "ref",
        "کد": "ref",
        "direction": "direction",
        "ماهیت": "direction",
        "amount_rial": "amount_rial",
        "amount": "amount_rial",
        "مبلغ": "amount_rial",
        "qty": "qty",
        "تعداد": "qty",
        "account_code": "account_code",
        "کد حساب": "account_code",
        "description": "description",
        "شرح": "description",
    },
}


def _parse_bool_flex(val: Any, default: bool = False) -> bool:
    if val is None or str(val).strip() == "":
        return default
    norm = normalize_digits(str(val)).strip().lower()
    if norm in ("1", "true", "yes", "y", "بله", "آری", "دارد", "تایید", "مشتری", "فروشنده"):
        return True
    if norm in ("0", "false", "no", "n", "خیر", "نه", "ندارد"):
        return False
    raise ValueError(f"مقدار بولی نامعتبر: {val!r}")


def _parse_flex_date(raw: Any) -> datetime.date:
    """Parse Jalali (13xx/14xx) or Gregorian (19xx/20xx) date string with Persian/Arabic digit support."""
    if isinstance(raw, datetime.datetime):
        return raw.date()
    if isinstance(raw, datetime.date):
        return raw
    if raw is None or not str(raw).strip():
        raise ValueError("تاریخ خالی است.")
    text = normalize_digits(str(raw)).strip()
    m = re.fullmatch(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", text)
    if not m:
        raise ValueError(f"فرمت تاریخ نامعتبر: {raw!r}")
    year = int(m.group(1))
    month = int(m.group(2))
    day = int(m.group(3))
    if 1250 <= year <= 1550:
        return jalali_to_gregorian(f"{year:04d}/{month:02d}/{day:02d}")
    return datetime.date(year, month, day)


def _cell_to_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime.datetime):
        return val.date().isoformat()
    if isinstance(val, datetime.date):
        return val.isoformat()
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, float):
        # openpyxl sometimes yields float for integer Excel cells like 1000.0
        if val.is_integer():
            return str(int(val))
        return format(val, "f").rstrip("0").rstrip(".")
    return str(val)


def parse_tabular_upload(
    *, file_name: str, file_bytes: bytes
) -> tuple[list[str], list[dict[str, str]]]:
    """Parse CSV or XLSX upload bytes into (headers, list_of_row_dicts)."""
    lower_name = (file_name or "").lower().strip()
    if lower_name.endswith(".xlsx"):
        try:
            wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=False)
            ws = wb.active
            raw_rows = list(ws.iter_rows(values_only=True))
            wb.close()
        except Exception as exc:
            raise ValidationError(f"خطا در خواندن فایل اکسل (.xlsx): {exc}") from exc
        if not raw_rows:
            raise ValidationError("فایل اکسل خالی است.")
        headers = [_cell_to_str(c).strip() for c in raw_rows[0]]
        headers = [h for h in headers if h != ""]
        if not headers:
            raise ValidationError("سرستون‌های فایل اکسل معتبر نیست.")
        col_count = len(headers)
        rows: list[dict[str, str]] = []
        for raw_row in raw_rows[1:]:
            values = [_cell_to_str(raw_row[i] if i < len(raw_row) else "").strip() for i in range(col_count)]
            if not any(values):
                continue
            rows.append({headers[i]: values[i] for i in range(col_count)})
        return headers, rows

    if lower_name.endswith(".csv") or not lower_name.endswith(".xlsx"):
        text: str | None = None
        for encoding in ("utf-8-sig", "utf-8", "cp1256"):
            try:
                text = file_bytes.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValidationError("کدگذاری فایل CSV پشتیبانی نمی‌شود (UTF-8 توصیه می‌شود).")
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise ValidationError("فایل CSV فاقد سرستون است.")
        headers = [str(h).strip() for h in reader.fieldnames if str(h).strip()]
        rows = []
        for raw_row in reader:
            cleaned = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k and k.strip()}
            if not any(cleaned.values()):
                continue
            rows.append(cleaned)
        return headers, rows

    raise ValidationError("فرمت فایل باید CSV یا XLSX باشد.")


def _resolve_column_mapping(
    import_type: str,
    raw_headers: list[str],
    explicit_mapping: dict[str, str] | None,
) -> dict[str, str]:
    """Return mapping canonical_field -> raw_header."""
    aliases = HEADER_ALIASES.get(import_type, {})
    mapping: dict[str, str] = {}
    for raw_h in raw_headers:
        canon = aliases.get(raw_h.strip().lower()) or aliases.get(raw_h.strip())
        if canon and canon not in mapping:
            mapping[canon] = raw_h
    if explicit_mapping:
        for canon_field, raw_h in explicit_mapping.items():
            if raw_h in raw_headers:
                mapping[canon_field] = raw_h
    return mapping


def _check_formula_cells(
    row_num: int,
    mapped_row: dict[str, str],
    warnings: list[str],
    formula_cells: list[dict[str, Any]],
) -> None:
    for col_name, val in mapped_row.items():
        if not val:
            continue
        stripped = val.lstrip(" ")
        if val[0] in FORMULA_PREFIXES or (stripped and stripped[0] in ("=", "+", "-", "@")):
            msg = f"ردیف {row_num} ستون «{col_name}» شامل کاراکتر شبه‌فرمول ({val[0]!r}) است و هنگام خروجی با ' ایمن‌سازی می‌شود."
            warnings.append(msg)
            formula_cells.append({"row": row_num, "column": col_name, "value": val})


def _validate_parties_rows(
    business: Business,
    raw_rows: list[dict[str, str]],
    col_map: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str], list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    warnings: list[str] = []
    formula_cells: list[dict[str, Any]] = []
    normalized_rows: list[dict[str, Any]] = []

    if "name" not in col_map:
        errors.append("ستون الزامی «نام» (name) در فایل یافت نشد.")
        return normalized_rows, errors, warnings, formula_cells

    existing_names = {
        n.strip().lower()
        for n in Party.objects.filter(business=business).values_list("name", flat=True)
    }
    seen_names: set[str] = set()

    for idx, raw in enumerate(raw_rows, start=2):
        mapped = {c: raw.get(h, "").strip() for c, h in col_map.items()}
        _check_formula_cells(idx, mapped, warnings, formula_cells)

        name = mapped.get("name", "").strip()
        if not name:
            errors.append(f"ردیف {idx}: نام شخص خالی است.")
            continue
        key = name.lower()
        if key in seen_names:
            errors.append(f"ردیف {idx}: نام شخص «{name}» در فایل تکراری است.")
            continue
        if key in existing_names:
            errors.append(f"ردیف {idx}: شخص «{name}» پیش‌تر در برنامه ثبت شده است.")
            continue
        seen_names.add(key)

        try:
            # Section 12-3: a person needs no role; old files with role columns still work.
            is_cust = _parse_bool_flex(mapped.get("is_customer"), default=False)
            is_vend = _parse_bool_flex(mapped.get("is_vendor"), default=False)
        except ValueError as exc:
            errors.append(f"ردیف {idx}: {exc}")
            continue

        normalized_rows.append(
            {
                "row_no": idx,
                "name": name,
                "is_customer": is_cust,
                "is_vendor": is_vend,
                "phone": normalize_digits(mapped.get("phone", "")),
                "group_name": mapped.get("group_name", ""),
                "payment_terms": mapped.get("payment_terms", ""),
            }
        )

    return normalized_rows, errors, warnings, formula_cells


def _validate_items_rows(
    business: Business,
    raw_rows: list[dict[str, str]],
    col_map: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str], list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    warnings: list[str] = []
    formula_cells: list[dict[str, Any]] = []
    normalized_rows: list[dict[str, Any]] = []

    for req in ("code", "name"):
        if req not in col_map:
            errors.append(f"ستون الزامی «{req}» در فایل کالا/خدمت یافت نشد.")
    if errors:
        return normalized_rows, errors, warnings, formula_cells

    existing_codes = {
        normalize_digits(c).strip()
        for c in Item.objects.filter(business=business).values_list("code", flat=True)
    }
    valid_rev_codes = set(
        Account.objects.filter(
            business=business, is_active=True, is_postable=True
        ).values_list("code", flat=True)
    )
    seen_codes: set[str] = set()

    for idx, raw in enumerate(raw_rows, start=2):
        mapped = {c: raw.get(h, "").strip() for c, h in col_map.items()}
        _check_formula_cells(idx, mapped, warnings, formula_cells)

        raw_type = normalize_digits(mapped.get("item_type", "goods")).strip().lower()
        if raw_type in ("", "goods", "کالا", "product"):
            item_type = Item.TYPE_GOODS
        elif raw_type in ("service", "خدمت", "خدمات"):
            item_type = Item.TYPE_SERVICE
        else:
            errors.append(f"ردیف {idx}: نوع کالا/خدمت «{raw_type}» نامعتبر است.")
            continue

        code = normalize_digits(mapped.get("code", "")).strip()
        name = mapped.get("name", "").strip()
        if not code or not name:
            errors.append(f"ردیف {idx}: کد و نام کالا/خدمت الزامی است.")
            continue
        if code in seen_codes:
            errors.append(f"ردیف {idx}: کد کالا «{code}» در فایل تکراری است.")
            continue
        if code in existing_codes:
            errors.append(f"ردیف {idx}: کد کالا «{code}» پیش‌تر در سیستم ثبت شده است.")
            continue
        seen_codes.add(code)

        base_unit = mapped.get("base_unit", "").strip() or "عدد"
        try:
            is_int_only = _parse_bool_flex(mapped.get("is_integer_only"), default=True)
        except ValueError as exc:
            errors.append(f"ردیف {idx}: {exc}")
            continue

        raw_price = mapped.get("default_sale_price", "0").strip() or "0"
        try:
            sale_price = parse_rial(raw_price)
            if sale_price < 0:
                raise ValueError("قیمت فروش نمی‌تواند منفی باشد.")
        except (ValueError, TypeError) as exc:
            errors.append(f"ردیف {idx}: قیمت فروش نامعتبر ({exc}).")
            continue

        rev_code = normalize_digits(mapped.get("revenue_account_code", "")).strip()
        if not rev_code:
            rev_code = "4101" if item_type == Item.TYPE_GOODS else "4102"
        if rev_code not in valid_rev_codes or not (rev_code.startswith("41") or rev_code.startswith("42")):
            errors.append(f"ردیف {idx}: حساب درآمد «{rev_code}» معتبر نیست (باید از گروه ۴۱ یا ۴۲ فعال باشد).")
            continue

        unit_conversions: list[tuple[str, int]] = []
        alt_unit = mapped.get("alt_unit", "").strip()
        alt_factor_raw = mapped.get("alt_factor", "").strip()
        if alt_unit or alt_factor_raw:
            if not alt_unit or not alt_factor_raw:
                errors.append(f"ردیف {idx}: نام واحد فرعی و ضریب تبدیل هر دو باید وارد شوند.")
                continue
            if alt_unit == base_unit:
                errors.append(f"ردیف {idx}: واحد فرعی «{alt_unit}» نمی‌تواند هم‌نام واحد پایه باشد.")
                continue
            try:
                factor_milli = parse_qty_milli(alt_factor_raw, integer_only=False)
                if factor_milli <= 0:
                    raise ValueError("ضریب تبدیل باید مثبت باشد.")
            except (ValueError, TypeError) as exc:
                errors.append(f"ردیف {idx}: ضریب تبدیل واحد نامعتبر ({exc}).")
                continue
            unit_conversions.append((alt_unit, factor_milli))

        normalized_rows.append(
            {
                "row_no": idx,
                "item_type": item_type,
                "code": code,
                "name": name,
                "base_unit": base_unit,
                "is_integer_only": is_int_only,
                "default_sale_price": sale_price,
                "barcode": normalize_digits(mapped.get("barcode", "")),
                "revenue_account_code": rev_code,
                "unit_conversions": unit_conversions,
            }
        )

    return normalized_rows, errors, warnings, formula_cells


def _validate_opening_balance_rows(
    business: Business,
    raw_rows: list[dict[str, str]],
    col_map: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str], list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    warnings: list[str] = []
    formula_cells: list[dict[str, Any]] = []
    normalized_rows: list[dict[str, Any]] = []

    for req in ("line_kind", "ref", "direction", "amount_rial"):
        if req not in col_map:
            errors.append(f"ستون الزامی «{req}» در فایل مانده افتتاحیه یافت نشد.")
    if errors:
        return normalized_rows, errors, warnings, formula_cells

    fa_by_name = {fa.name.strip(): fa for fa in FinancialAccount.objects.filter(business=business, is_active=True)}
    party_by_name = {p.name.strip(): p for p in Party.objects.filter(business=business, is_active=True)}
    item_by_code = {it.code.strip(): it for it in Item.objects.filter(business=business, item_type=Item.TYPE_GOODS, is_active=True)}
    acc_by_code = {a.code.strip(): a for a in Account.objects.filter(business=business, is_active=True, is_postable=True)}

    effective_date_val: datetime.date | None = None

    for idx, raw in enumerate(raw_rows, start=2):
        mapped = {c: raw.get(h, "").strip() for c, h in col_map.items()}
        _check_formula_cells(idx, mapped, warnings, formula_cells)

        if mapped.get("effective_date"):
            try:
                parsed_d = _parse_flex_date(mapped["effective_date"])
                if effective_date_val is None:
                    effective_date_val = parsed_d
            except ValueError as exc:
                errors.append(f"ردیف {idx}: {exc}")
                continue

        kind_raw = mapped.get("line_kind", "").strip().lower()
        kind_map = {
            "cash_bank": OpeningBatchLine.KIND_CASH_BANK,
            "صندوق/بانک": OpeningBatchLine.KIND_CASH_BANK,
            "صندوق": OpeningBatchLine.KIND_CASH_BANK,
            "بانک": OpeningBatchLine.KIND_CASH_BANK,
            "party": OpeningBatchLine.KIND_PARTY,
            "طرف‌حساب": OpeningBatchLine.KIND_PARTY,
            "طرف حساب": OpeningBatchLine.KIND_PARTY,
            "inventory": OpeningBatchLine.KIND_INVENTORY,
            "موجودی": OpeningBatchLine.KIND_INVENTORY,
            "موجودی کالا": OpeningBatchLine.KIND_INVENTORY,
            "کالا": OpeningBatchLine.KIND_INVENTORY,
            "other_account": OpeningBatchLine.KIND_OTHER_ACCOUNT,
            "حساب": OpeningBatchLine.KIND_OTHER_ACCOUNT,
            "سایر حساب‌ها": OpeningBatchLine.KIND_OTHER_ACCOUNT,
        }
        line_kind = kind_map.get(kind_raw)
        if not line_kind:
            errors.append(f"ردیف {idx}: نوع ردیف افتتاحیه «{kind_raw}» نامعتبر است.")
            continue

        dir_raw = mapped.get("direction", "").strip().lower()
        if dir_raw in ("debit", "dr", "بدهکار", "بد"):
            direction = OpeningBatchLine.DIR_DEBIT
        elif dir_raw in ("credit", "cr", "بستانکار", "بس"):
            direction = OpeningBatchLine.DIR_CREDIT
        else:
            errors.append(f"ردیف {idx}: ماهیت بدهکار/بستانکار نامعتبر: {dir_raw!r}")
            continue

        try:
            amt = parse_rial(mapped.get("amount_rial", ""))
            if amt <= 0:
                raise ValueError("مبلغ باید بزرگ‌تر از صفر باشد.")
        except (ValueError, TypeError) as exc:
            errors.append(f"ردیف {idx}: مبلغ نامعتبر ({exc}).")
            continue

        ref = mapped.get("ref", "").strip()
        acc_code = normalize_digits(mapped.get("account_code", "")).strip()
        row_data: dict[str, Any] = {
            "row_no": idx,
            "effective_date": (effective_date_val or today_tehran()).isoformat(),
            "line_kind": line_kind,
            "direction": direction,
            "amount_rial": amt,
            "description": mapped.get("description", ""),
        }

        if line_kind == OpeningBatchLine.KIND_CASH_BANK:
            fa = fa_by_name.get(ref)
            if fa is None:
                errors.append(f"ردیف {idx}: صندوق/بانک «{ref}» یافت نشد.")
                continue
            row_data["financial_account_id"] = fa.id
            row_data["ref_label"] = fa.name
        elif line_kind == OpeningBatchLine.KIND_PARTY:
            p = party_by_name.get(ref)
            if p is None:
                errors.append(f"ردیف {idx}: شخص «{ref}» یافت نشد.")
                continue
            if acc_code not in ("1104", "2101"):
                # No account given: a debit balance is a claim (1104), a credit balance a debt (2101).
                acc_code = "1104" if direction == OpeningBatchLine.DIR_DEBIT else "2101"
            row_data["party_id"] = p.id
            row_data["party_account_code"] = acc_code
            row_data["ref_label"] = f"{p.name} ({acc_code})"
        elif line_kind == OpeningBatchLine.KIND_INVENTORY:
            it = item_by_code.get(normalize_digits(ref))
            if it is None:
                errors.append(f"ردیف {idx}: کالای فعال «{ref}» یافت نشد.")
                continue
            try:
                qty_milli = parse_qty_milli(mapped.get("qty", ""), integer_only=it.is_integer_only)
                if qty_milli <= 0:
                    raise ValueError("تعداد باید مثبت باشد.")
            except (ValueError, TypeError) as exc:
                errors.append(f"ردیف {idx}: تعداد کالای افتتاحیه نامعتبر ({exc}).")
                continue
            row_data["item_id"] = it.id
            row_data["qty_milli"] = qty_milli
            row_data["ref_label"] = f"{it.code} - {it.name}"
        elif line_kind == OpeningBatchLine.KIND_OTHER_ACCOUNT:
            code_to_use = normalize_digits(acc_code or ref)
            acc = acc_by_code.get(code_to_use)
            if acc is None:
                errors.append(f"ردیف {idx}: حساب معین «{code_to_use}» یافت نشد.")
                continue
            row_data["account_id"] = acc.id
            row_data["ref_label"] = f"{acc.code} - {acc.name}"

        normalized_rows.append(row_data)

    return normalized_rows, errors, warnings, formula_cells


def stage_import_file(
    *,
    business: Business,
    import_type: str,
    file_name: str,
    file_bytes: bytes,
    actor: User,
    column_mapping: dict[str, str] | None = None,
    ip_address: str | None = None,
) -> ImportBatch:
    """Parse and validate CSV/XLSX into a staging ImportBatch with zero financial side effects."""
    needed_perm = (
        PERM_MANUAL_JOURNAL
        if import_type == ImportBatch.TYPE_OPENING_BALANCE
        else PERM_ADD_ACCOUNT
    )
    require_business_permission(
        actor,
        business,
        needed_perm,
        resource_type="ImportBatch",
        ip_address=ip_address,
        action_label=f"stage_import_{import_type}",
    )

    if import_type not in (
        ImportBatch.TYPE_PARTIES,
        ImportBatch.TYPE_ITEMS,
        ImportBatch.TYPE_OPENING_BALANCE,
    ):
        raise ValidationError("نوع ورود داده نامعتبر است.")

    file_sha256 = hashlib.sha256(file_bytes).hexdigest()
    if ImportBatch.objects.filter(
        business=business, file_sha256=file_sha256, status=ImportBatch.STATUS_COMMITTED
    ).exists():
        record_audit_event(
            event_type="import_duplicate_hash_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="ImportBatch",
            details={"file_name": file_name, "file_sha256": file_sha256},
            ip_address=ip_address,
        )
        raise ValidationError("این فایل قبلاً با همین هش (SHA-256) قطعی و وارد سیستم شده است.")

    headers, raw_rows = parse_tabular_upload(file_name=file_name, file_bytes=file_bytes)
    if not raw_rows:
        raise ValidationError("فایل فاقد ردیف داده است.")

    col_map = _resolve_column_mapping(import_type, headers, column_mapping)

    if import_type == ImportBatch.TYPE_PARTIES:
        norm_rows, errors, warnings, formula_cells = _validate_parties_rows(business, raw_rows, col_map)
    elif import_type == ImportBatch.TYPE_ITEMS:
        norm_rows, errors, warnings, formula_cells = _validate_items_rows(business, raw_rows, col_map)
    else:
        norm_rows, errors, warnings, formula_cells = _validate_opening_balance_rows(business, raw_rows, col_map)

    preview_summary = {
        "raw_headers": headers,
        "column_mapping": col_map,
        "total_rows": len(raw_rows),
        "valid_count": len(norm_rows),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
        "formula_cells": formula_cells,
        "normalized_rows": norm_rows,
        "can_commit": len(errors) == 0 and len(norm_rows) > 0,
    }

    batch = ImportBatch.objects.create(
        business=business,
        import_type=import_type,
        file_name=file_name[:255],
        file_sha256=file_sha256,
        column_mapping=col_map,
        status=ImportBatch.STATUS_STAGED,
        preview_summary=preview_summary,
        created_by=actor,
    )

    record_audit_event(
        event_type="import_batch_staged",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=actor,
        resource_type="ImportBatch",
        resource_id=str(batch.pk),
        details={
            "import_type": import_type,
            "file_name": file_name,
            "file_sha256": file_sha256,
            "valid_count": len(norm_rows),
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        ip_address=ip_address,
    )
    return batch


def commit_import_batch(
    *,
    batch: ImportBatch,
    actor: User,
    ip_address: str | None = None,
) -> ImportBatch:
    """Atomically commit a validated staged ImportBatch or roll back with zero partial effects."""
    business = batch.business
    needed_perm = (
        PERM_MANUAL_JOURNAL
        if batch.import_type == ImportBatch.TYPE_OPENING_BALANCE
        else PERM_ADD_ACCOUNT
    )
    require_business_permission(
        actor,
        business,
        needed_perm,
        resource_type="ImportBatch",
        resource_id=str(batch.pk),
        ip_address=ip_address,
        action_label=f"commit_import_{batch.import_type}",
    )

    if batch.status == ImportBatch.STATUS_COMMITTED:
        raise ValidationError("این دسته ورود داده پیش‌تر قطعی شده است.")

    if ImportBatch.objects.filter(
        business=business,
        file_sha256=batch.file_sha256,
        status=ImportBatch.STATUS_COMMITTED,
    ).exists():
        raise ValidationError("فایل با این هش (SHA-256) پیش‌تر قطعی شده است.")

    summary = batch.preview_summary or {}
    errors = summary.get("errors") or []
    norm_rows = summary.get("normalized_rows") or []
    if errors or not norm_rows:
        raise ValidationError("به دلیل وجود خطا در پیش‌نمایش یا نبود ردیف معتبر، ثبت قطعی ممکن نیست.")

    created_ids: list[int] = []
    try:
        with transaction.atomic():
            locked = ImportBatch.objects.select_for_update().get(pk=batch.pk)
            if locked.status == ImportBatch.STATUS_COMMITTED:
                raise ValidationError("این دسته پیش‌تر قطعی شده است.")

            if locked.import_type == ImportBatch.TYPE_PARTIES:
                for row in norm_rows:
                    p = create_party(
                        business=business,
                        name=row["name"],
                        is_customer=row["is_customer"],
                        is_vendor=row["is_vendor"],
                        actor=actor,
                        phone=row.get("phone", ""),
                        group_name=row.get("group_name", ""),
                        payment_terms=row.get("payment_terms", ""),
                        ip_address=ip_address,
                    )
                    created_ids.append(p.id)
            elif locked.import_type == ImportBatch.TYPE_ITEMS:
                for row in norm_rows:
                    it = create_item(
                        business=business,
                        item_type=row["item_type"],
                        code=row["code"],
                        name=row["name"],
                        actor=actor,
                        base_unit=row["base_unit"],
                        is_integer_only=row["is_integer_only"],
                        default_sale_price=row["default_sale_price"],
                        revenue_account=row["revenue_account_code"],
                        barcode=row.get("barcode", ""),
                        unit_conversions=[tuple(uc) for uc in row.get("unit_conversions", [])],
                        ip_address=ip_address,
                    )
                    created_ids.append(it.id)
            elif locked.import_type == ImportBatch.TYPE_OPENING_BALANCE:
                wh = ensure_default_warehouse(business)
                eff_date = datetime.date.fromisoformat(norm_rows[0]["effective_date"])
                line_inputs = []
                for row in norm_rows:
                    line_inputs.append(
                        OpeningLineInput(
                            line_kind=row["line_kind"],
                            direction=row["direction"],
                            amount_rial=row["amount_rial"],
                            financial_account=row.get("financial_account_id"),
                            party=row.get("party_id"),
                            party_account_code=row.get("party_account_code", ""),
                            item=row.get("item_id"),
                            warehouse=wh.id if row["line_kind"] == OpeningBatchLine.KIND_INVENTORY else None,
                            qty_milli=row.get("qty_milli", 0),
                            account=row.get("account_id"),
                            description=row.get("description", ""),
                        )
                    )
                opening_batch = post_opening_balance(
                    business=business,
                    effective_date=eff_date,
                    lines=line_inputs,
                    actor=actor,
                    description=f"افتتاحیه ایمپورت‌شده از {locked.file_name}",
                    ip_address=ip_address,
                )
                created_ids.append(opening_batch.id)

            locked.status = ImportBatch.STATUS_COMMITTED
            locked.committed_at = timezone.now()
            locked.result_report = {
                "committed_count": len(norm_rows),
                "created_ids": created_ids,
            }
            locked.save(update_fields=["status", "committed_at", "result_report"])
            batch = locked

            record_audit_event(
                event_type="import_batch_committed",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="ImportBatch",
                resource_id=str(batch.pk),
                details={
                    "import_type": batch.import_type,
                    "committed_count": len(norm_rows),
                    "file_sha256": batch.file_sha256,
                },
                ip_address=ip_address,
            )
    except IntegrityError as exc:
        record_audit_event(
            event_type="import_batch_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="ImportBatch",
            resource_id=str(batch.pk),
            details={"error": "هش فایل تکراری یا خطای یکتایی در قطعی‌سازی"},
            ip_address=ip_address,
        )
        raise ValidationError("ورود تکراری یا خطای یکتایی هنگام ثبت قطعی داده‌ها رخ داد.") from exc
    except ValidationError as exc:
        record_audit_event(
            event_type="import_batch_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="ImportBatch",
            resource_id=str(batch.pk),
            details={"error": str(exc)},
            ip_address=ip_address,
        )
        raise

    return batch

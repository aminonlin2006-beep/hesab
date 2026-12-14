"""Domain services for FiscalYear, Chart of Accounts, JournalEntry posting, and reversal."""

from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import dataclass
from typing import Iterable, Sequence

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max, Sum
from django.utils import timezone

from apps.core.models import AuditEvent, Business, DocumentCounter, SettingChange, User
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_LOCK_AND_CLOSE,
    PERM_MANAGE_SETTINGS,
    PERM_MANUAL_JOURNAL,
    PERM_POST_DOCUMENT,
    PERM_REVERSE_DOCUMENT,
)
from apps.core.services import (
    record_audit_event,
    require_business_permission,
    update_business_settings,
)
from apps.core.types import normalize_digits
from apps.ledger.coa import (
    CLOSING_ONLY_ACCOUNT_CODES,
    CONTROL_ACCOUNT_CODES,
    DEFAULT_COA_SPECS,
)
from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine


@dataclass(frozen=True)
class JournalLineInput:
    """Normalized input for a single journal line."""

    account: Account | str | int
    debit: int = 0
    credit: int = 0
    description: str = ""
    dimension_type: str = Account.DIM_NONE
    dimension_id: int | None = None
    rule_code: str = ""


_SOURCE_PARITY_CHECKER = None


def register_source_parity_checker(fn) -> None:
    """Register Fix-00 assert_source_parity callback from reporting without circular imports."""
    global _SOURCE_PARITY_CHECKER
    _SOURCE_PARITY_CHECKER = fn


def verify_source_parity(business: Business, source_type: str, source_id: int) -> None:
    """Invoke registered source-parity check inside atomic posting/reversal transactions."""
    if _SOURCE_PARITY_CHECKER is None:
        raise RuntimeError(
            "assert_source_parity checker is not registered; ensure ReportingConfig.ready() ran."
        )
    _SOURCE_PARITY_CHECKER(source_type, source_id, business=business)


def _reject(
    *,
    event_type: str,
    business: Business,
    actor: User,
    message: str,
    resource_type: str = "",
    resource_id: str = "",
    details: dict | None = None,
    ip_address: str | None = None,
) -> None:
    """Record a rejected AuditEvent and raise ValidationError."""
    record_audit_event(
        event_type=event_type,
        status=AuditEvent.STATUS_REJECTED,
        business=business,
        actor=actor,
        resource_type=resource_type,
        resource_id=resource_id,
        details={"error": message, **(details or {})},
        ip_address=ip_address,
    )
    raise ValidationError(message)


def seed_default_coa(
    business: Business,
    actor: User | None = None,
    *,
    ip_address: str | None = None,
) -> list[Account]:
    """Idempotently create the Section 6 default Chart of Accounts for a business."""
    if actor is not None:
        require_business_permission(
            actor,
            business,
            PERM_MANAGE_SETTINGS,
            resource_type="Account",
            resource_id=str(business.pk),
            ip_address=ip_address,
            action_label="seed_default_coa",
        )

    created: list[Account] = []
    by_code: dict[str, Account] = {
        acc.code: acc for acc in Account.objects.filter(business=business)
    }

    with transaction.atomic():
        for level in (1, 2, 3):
            for spec in DEFAULT_COA_SPECS:
                if spec.level != level:
                    continue
                if spec.code in by_code:
                    continue
                parent = by_code[spec.parent_code] if spec.parent_code else None
                acc = Account.objects.create(
                    business=business,
                    code=spec.code,
                    name=spec.name,
                    level=spec.level,
                    parent=parent,
                    normal_balance=spec.normal_balance,
                    is_postable=(spec.level == Account.LEVEL_SUBSIDIARY),
                    control_dimension_type=spec.control_dimension_type,
                    is_system=True,
                    is_active=spec.is_active,
                )
                by_code[spec.code] = acc
                created.append(acc)

    if created and actor is not None:
        record_audit_event(
            event_type="coa_seeded",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="Business",
            resource_id=str(business.pk),
            details={"created_count": len(created)},
            ip_address=ip_address,
        )
    return list(by_code.values())


def create_fiscal_year(
    *,
    business: Business,
    name: str,
    start_date: datetime.date,
    end_date: datetime.date,
    actor: User,
    ip_address: str | None = None,
) -> FiscalYear:
    """Create a non-overlapping FiscalYear (manager only)."""
    require_business_permission(
        actor,
        business,
        PERM_LOCK_AND_CLOSE,
        resource_type="FiscalYear",
        ip_address=ip_address,
        action_label="create_fiscal_year",
    )

    clean_name = (name or "").strip()
    if not clean_name:
        _reject(
            event_type="fiscal_year_rejected",
            business=business,
            actor=actor,
            message="عنوان سال مالی الزامی است.",
            resource_type="FiscalYear",
            ip_address=ip_address,
        )
    if start_date > end_date:
        _reject(
            event_type="fiscal_year_rejected",
            business=business,
            actor=actor,
            message="تاریخ شروع سال مالی باید کوچک‌تر یا مساوی تاریخ پایان باشد.",
            resource_type="FiscalYear",
            ip_address=ip_address,
        )

    try:
        with transaction.atomic():
            fy = FiscalYear.objects.create(
                business=business,
                name=clean_name,
                start_date=start_date,
                end_date=end_date,
                status=FiscalYear.STATUS_OPEN,
            )
    except IntegrityError as exc:
        _reject(
            event_type="fiscal_year_rejected",
            business=business,
            actor=actor,
            message="بازه تاریخ سال مالی با سال مالی دیگری هم‌پوشانی دارد.",
            resource_type="FiscalYear",
            details={"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
            ip_address=ip_address,
        )
        raise ValidationError("بازه تاریخ سال مالی هم‌پوشانی دارد.") from exc

    record_audit_event(
        event_type="fiscal_year_created",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=actor,
        resource_type="FiscalYear",
        resource_id=str(fy.pk),
        details={
            "name": fy.name,
            "start_date": fy.start_date.isoformat(),
            "end_date": fy.end_date.isoformat(),
        },
        ip_address=ip_address,
    )
    return fy


def set_lock_date(
    *,
    business: Business,
    lock_date: datetime.date | None,
    reason: str,
    actor: User,
    ip_address: str | None = None,
) -> list[SettingChange]:
    """Set Business.lock_date (manager only, mandatory reason, logs SettingChange & AuditEvent)."""
    return update_business_settings(
        business=business,
        actor=actor,
        updates={"lock_date": lock_date},
        reason=reason,
        ip_address=ip_address,
    )


def create_subsidiary_account(
    *,
    business: Business,
    parent_code: str,
    code: str,
    name: str,
    normal_balance: str,
    actor: User,
    control_dimension_type: str = Account.DIM_NONE,
    ip_address: str | None = None,
) -> Account:
    """Create a new level-3 subsidiary account under an existing level-2 general account."""
    require_business_permission(
        actor,
        business,
        PERM_ADD_ACCOUNT,
        resource_type="Account",
        ip_address=ip_address,
        action_label="create_subsidiary_account",
    )

    clean_parent = normalize_digits(parent_code)
    clean_code = normalize_digits(code)
    clean_name = (name or "").strip()

    if not clean_name:
        _reject(
            event_type="account_create_rejected",
            business=business,
            actor=actor,
            message="نام حساب الزامی است.",
            resource_type="Account",
            ip_address=ip_address,
        )
    if not clean_code.isdigit() or len(clean_code) < 4 or len(clean_code) > 16:
        _reject(
            event_type="account_create_rejected",
            business=business,
            actor=actor,
            message="کد حساب معین باید عددی و دست‌کم ۴ رقمی باشد.",
            resource_type="Account",
            ip_address=ip_address,
        )

    parent = Account.objects.filter(
        business=business, code=clean_parent, level=Account.LEVEL_GENERAL
    ).first()
    if parent is None:
        _reject(
            event_type="account_create_rejected",
            business=business,
            actor=actor,
            message="حساب کل والد یافت نشد.",
            resource_type="Account",
            ip_address=ip_address,
        )

    if not clean_code.startswith(parent.code):
        _reject(
            event_type="account_create_rejected",
            business=business,
            actor=actor,
            message=f"کد حساب معین باید با کد حساب کل ({parent.code}) شروع شود.",
            resource_type="Account",
            ip_address=ip_address,
        )

    if Account.objects.filter(business=business, code=clean_code).exists():
        _reject(
            event_type="account_create_rejected",
            business=business,
            actor=actor,
            message="کد حساب تکراری است.",
            resource_type="Account",
            ip_address=ip_address,
        )

    if normal_balance not in (Account.BALANCE_DEBIT, Account.BALANCE_CREDIT):
        _reject(
            event_type="account_create_rejected",
            business=business,
            actor=actor,
            message="ماهیت حساب نامعتبر است.",
            resource_type="Account",
            ip_address=ip_address,
        )

    account = Account.objects.create(
        business=business,
        code=clean_code,
        name=clean_name,
        level=Account.LEVEL_SUBSIDIARY,
        parent=parent,
        normal_balance=normal_balance,
        is_postable=True,
        control_dimension_type=control_dimension_type,
        is_system=False,
        is_active=True,
    )
    record_audit_event(
        event_type="account_created",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=actor,
        resource_type="Account",
        resource_id=str(account.pk),
        details={"code": account.code, "name": account.name, "parent": parent.code},
        ip_address=ip_address,
    )
    return account


def deactivate_account(
    *,
    account: Account,
    actor: User,
    ip_address: str | None = None,
) -> Account:
    """Deactivate a non-system account (system accounts cannot be deactivated)."""
    require_business_permission(
        actor,
        account.business,
        PERM_MANAGE_SETTINGS,
        resource_type="Account",
        resource_id=str(account.pk),
        ip_address=ip_address,
        action_label="deactivate_account",
    )

    if account.is_system:
        _reject(
            event_type="account_deactivate_rejected",
            business=account.business,
            actor=actor,
            message="حساب سیستمی قابل غیرفعال‌سازی نیست.",
            resource_type="Account",
            resource_id=str(account.pk),
            ip_address=ip_address,
        )

    if account.is_active:
        account.is_active = False
        account.save()
        record_audit_event(
            event_type="account_deactivated",
            status=AuditEvent.STATUS_SUCCESS,
            business=account.business,
            actor=actor,
            resource_type="Account",
            resource_id=str(account.pk),
            details={"code": account.code},
            ip_address=ip_address,
        )
    return account


def _resolve_account(business: Business, ref: Account | str | int) -> Account | None:
    if isinstance(ref, Account):
        return ref if ref.business_id == business.id else None
    if isinstance(ref, int) and not isinstance(ref, bool):
        return Account.objects.filter(business=business, pk=ref).first()
    if isinstance(ref, str):
        code = normalize_digits(ref)
        return Account.objects.filter(business=business, code=code).first()
    return None


def _coerce_line(item: JournalLineInput | dict) -> JournalLineInput:
    if isinstance(item, JournalLineInput):
        return item
    if isinstance(item, dict):
        return JournalLineInput(
            account=item["account"],
            debit=item.get("debit", 0),
            credit=item.get("credit", 0),
            description=item.get("description", ""),
            dimension_type=item.get("dimension_type", Account.DIM_NONE),
            dimension_id=item.get("dimension_id"),
            rule_code=item.get("rule_code", ""),
        )
    raise TypeError(f"Unsupported line item type: {type(item).__name__}")


def _compute_payload_hash(
    *,
    business_id: int,
    effective_date: datetime.date,
    description: str,
    entry_role: str,
    rule_code: str,
    source_type: str,
    source_id: int | None,
    resolved_lines: Sequence[tuple[Account, int, int, str, str, int | None, str]],
) -> str:
    payload = {
        "business_id": business_id,
        "effective_date": effective_date.isoformat(),
        "description": description.strip(),
        "entry_role": entry_role,
        "rule_code": rule_code,
        "source_type": source_type,
        "source_id": source_id,
        "lines": [
            {
                "account_id": acc.id,
                "debit": debit,
                "credit": credit,
                "description": desc.strip(),
                "dimension_type": dim_type,
                "dimension_id": dim_id,
                "rule_code": l_rule,
            }
            for acc, debit, credit, desc, dim_type, dim_id, l_rule in resolved_lines
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _dimension_exists(business: Business, dim_type: str, dim_id: int | None) -> bool:
    """Review 2026-12-14 (M-H14): a control-account detail must point at a real
    party / item / cash or bank account of the same business."""
    if dim_id is None:
        return False
    if dim_type == Account.DIM_PARTY:
        from apps.commerce.models import Party

        return Party.objects.filter(business_id=business.id, pk=dim_id).exists()
    if dim_type == Account.DIM_ITEM:
        from apps.inventory.models import Item

        return Item.objects.filter(business_id=business.id, pk=dim_id).exists()
    if dim_type in (Account.DIM_CASH_ACCOUNT, Account.DIM_BANK_ACCOUNT):
        from apps.treasury.models import FinancialAccount

        kind = FinancialAccount.TYPE_CASH if dim_type == Account.DIM_CASH_ACCOUNT else FinancialAccount.TYPE_BANK
        return FinancialAccount.objects.filter(business_id=business.id, pk=dim_id, account_type=kind).exists()
    return True


def _validate_and_resolve_entry(
    *,
    business: Business,
    effective_date: datetime.date,
    description: str,
    lines: Iterable[JournalLineInput | dict],
    actor: User,
    fiscal_year: FiscalYear | None,
    is_manual: bool,
    rule_code: str,
    ip_address: str | None,
    event_type_on_reject: str,
    skip_lock_date_check: bool = False,
) -> tuple[FiscalYear, list[tuple[Account, int, int, str, str, int | None, str]]]:
    if not isinstance(effective_date, datetime.date):
        _reject(
            event_type=event_type_on_reject,
            business=business,
            actor=actor,
            message="تاریخ مؤثر نامعتبر است.",
            ip_address=ip_address,
        )

    if not skip_lock_date_check and business.lock_date is not None and effective_date <= business.lock_date:
        _reject(
            event_type=event_type_on_reject,
            business=business,
            actor=actor,
            message="تاریخ سند در بازه قفل‌شده قرار دارد و ثبت آن مجاز نیست.",
            details={"effective_date": effective_date.isoformat(), "lock_date": business.lock_date.isoformat()},
            ip_address=ip_address,
        )

    if fiscal_year is None:
        fiscal_year = FiscalYear.objects.filter(
            business=business,
            start_date__lte=effective_date,
            end_date__gte=effective_date,
        ).first()

    if fiscal_year is None or fiscal_year.business_id != business.id:
        _reject(
            event_type=event_type_on_reject,
            business=business,
            actor=actor,
            message="سال مالی متناظر با تاریخ مؤثر یافت نشد.",
            ip_address=ip_address,
        )
    if fiscal_year.status != FiscalYear.STATUS_OPEN:
        _reject(
            event_type=event_type_on_reject,
            business=business,
            actor=actor,
            message="سال مالی بسته است و امکان ثبت سند وجود ندارد.",
            resource_type="FiscalYear",
            resource_id=str(fiscal_year.pk),
            ip_address=ip_address,
        )
    if not (fiscal_year.start_date <= effective_date <= fiscal_year.end_date):
        _reject(
            event_type=event_type_on_reject,
            business=business,
            actor=actor,
            message="تاریخ سند خارج از بازه سال مالی انتخاب‌شده است.",
            resource_type="FiscalYear",
            resource_id=str(fiscal_year.pk),
            ip_address=ip_address,
        )

    raw_lines = [_coerce_line(item) for item in lines]
    if len(raw_lines) < 2:
        _reject(
            event_type=event_type_on_reject,
            business=business,
            actor=actor,
            message="سند حسابداری باید دست‌کم دو ردیف داشته باشد.",
            ip_address=ip_address,
        )

    resolved: list[tuple[Account, int, int, str, str, int | None, str]] = []
    total_debit = 0
    total_credit = 0

    for idx, line in enumerate(raw_lines, start=1):
        if isinstance(line.debit, (float, bool)) or isinstance(line.credit, (float, bool)):
            raise TypeError("float/bool is forbidden for journal line amounts")
        if not isinstance(line.debit, int) or not isinstance(line.credit, int):
            raise TypeError("Journal line amounts must be integer Rials")

        if line.debit < 0 or line.credit < 0:
            _reject(
                event_type=event_type_on_reject,
                business=business,
                actor=actor,
                message=f"ردیف {idx}: مبلغ منفی مجاز نیست.",
                ip_address=ip_address,
            )
        if not ((line.debit > 0 and line.credit == 0) or (line.credit > 0 and line.debit == 0)):
            _reject(
                event_type=event_type_on_reject,
                business=business,
                actor=actor,
                message=f"ردیف {idx}: دقیقاً یکی از دو ستون بدهکار یا بستانکار باید بزرگ‌تر از صفر باشد.",
                ip_address=ip_address,
            )

        account = _resolve_account(business, line.account)
        if account is None:
            _reject(
                event_type=event_type_on_reject,
                business=business,
                actor=actor,
                message=f"ردیف {idx}: حساب انتخاب‌شده یافت نشد.",
                ip_address=ip_address,
            )
        if not account.is_postable:
            _reject(
                event_type=event_type_on_reject,
                business=business,
                actor=actor,
                message=f"ردیف {idx}: ثبت روی حساب غیرمعین ({account.code}) مجاز نیست.",
                ip_address=ip_address,
            )
        if not account.is_active:
            _reject(
                event_type=event_type_on_reject,
                business=business,
                actor=actor,
                message=f"ردیف {idx}: حساب {account.code} غیرفعال است.",
                ip_address=ip_address,
            )

        if is_manual or rule_code == "P-21":
            if (
                account.code in CONTROL_ACCOUNT_CODES
                or account.control_dimension_type != Account.DIM_NONE
                or account.code in CLOSING_ONLY_ACCOUNT_CODES
            ):
                _reject(
                    event_type=event_type_on_reject,
                    business=business,
                    actor=actor,
                    message=f"ثبت سند دستی روی حساب کنترلی/محدود ({account.code}) ممنوع است.",
                    details={"account_code": account.code},
                    ip_address=ip_address,
                )

        if account.control_dimension_type != Account.DIM_NONE:
            if (
                line.dimension_type != account.control_dimension_type
                or line.dimension_id is None
            ):
                _reject(
                    event_type=event_type_on_reject,
                    business=business,
                    actor=actor,
                    message=f"ردیف {idx}: تفصیلی اجباری ({account.control_dimension_type}) برای حساب {account.code} الزامی است.",
                    ip_address=ip_address,
                )
            # Review 2026-12-14 (M-H14): the detail must exist and belong to this business.
            if not _dimension_exists(business, account.control_dimension_type, line.dimension_id):
                _reject(
                    event_type=event_type_on_reject,
                    business=business,
                    actor=actor,
                    message=f"ردیف {idx}: تفصیلی انتخاب‌شده برای حساب {account.code} در این کسب‌وکار پیدا نشد.",
                    details={"dimension_type": account.control_dimension_type, "dimension_id": line.dimension_id},
                    ip_address=ip_address,
                )

        total_debit += line.debit
        total_credit += line.credit
        resolved.append(
            (
                account,
                line.debit,
                line.credit,
                line.description,
                line.dimension_type,
                line.dimension_id,
                line.rule_code or rule_code,
            )
        )

    if total_debit <= 0 or total_debit != total_credit:
        _reject(
            event_type=event_type_on_reject,
            business=business,
            actor=actor,
            message="سند نامتوازن است (جمع بدهکار باید برابر جمع بستانکار و بزرگ‌تر از صفر باشد).",
            details={"total_debit": total_debit, "total_credit": total_credit},
            ip_address=ip_address,
        )

    return fiscal_year, resolved


def create_draft_journal_entry(
    *,
    business: Business,
    effective_date: datetime.date,
    description: str,
    lines: Iterable[JournalLineInput | dict],
    actor: User,
    fiscal_year: FiscalYear | None = None,
    rule_code: str = "P-21",
    is_manual: bool = True,
    ip_address: str | None = None,
) -> JournalEntry:
    """Create a balanced draft JournalEntry (no number allocated until posting)."""
    perm = PERM_MANUAL_JOURNAL if (is_manual or rule_code == "P-21") else PERM_POST_DOCUMENT
    require_business_permission(
        actor,
        business,
        perm,
        resource_type="JournalEntry",
        ip_address=ip_address,
        action_label="create_draft_journal_entry",
    )

    fy, resolved = _validate_and_resolve_entry(
        business=business,
        effective_date=effective_date,
        description=description,
        lines=lines,
        actor=actor,
        fiscal_year=fiscal_year,
        is_manual=is_manual,
        rule_code=rule_code,
        ip_address=ip_address,
        event_type_on_reject="journal_draft_rejected",
    )

    with transaction.atomic():
        entry = JournalEntry.objects.create(
            business=business,
            fiscal_year=fy,
            number=None,
            effective_date=effective_date,
            posted_at=None,
            description=(description or "").strip(),
            status=JournalEntry.STATUS_DRAFT,
            entry_role=JournalEntry.ROLE_PRIMARY,
            rule_code=rule_code,
            created_by=actor,
        )
        JournalLine.objects.bulk_create(
            [
                JournalLine(
                    journal_entry=entry,
                    line_no=idx,
                    account=acc,
                    debit=debit,
                    credit=credit,
                    description=desc,
                    dimension_type=dim_type,
                    dimension_id=dim_id,
                    rule_code=l_rule,
                )
                for idx, (acc, debit, credit, desc, dim_type, dim_id, l_rule) in enumerate(
                    resolved, start=1
                )
            ]
        )
    return entry


def post_journal_entry(
    *,
    business: Business,
    effective_date: datetime.date,
    description: str,
    lines: Iterable[JournalLineInput | dict],
    actor: User,
    fiscal_year: FiscalYear | None = None,
    source_type: str = "",
    source_id: int | None = None,
    entry_role: str = JournalEntry.ROLE_PRIMARY,
    rule_code: str = "P-21",
    generation: int = 1,
    idempotency_key: str | None = None,
    is_manual: bool = True,
    draft_entry: JournalEntry | None = None,
    ip_address: str | None = None,
    skip_lock_date_check: bool = False,
) -> JournalEntry:
    """Validate and atomically post a JournalEntry, allocating number via DocumentCounter last."""
    perm = PERM_MANUAL_JOURNAL if (is_manual or rule_code == "P-21") else PERM_POST_DOCUMENT
    require_business_permission(
        actor,
        business,
        perm,
        resource_type="JournalEntry",
        resource_id=str(draft_entry.pk) if draft_entry else "",
        ip_address=ip_address,
        action_label="post_journal_entry",
    )

    clean_idem = (idempotency_key or "").strip() or None

    fy, resolved = _validate_and_resolve_entry(
        business=business,
        effective_date=effective_date,
        description=description,
        lines=lines,
        actor=actor,
        fiscal_year=fiscal_year,
        is_manual=is_manual,
        rule_code=rule_code,
        ip_address=ip_address,
        event_type_on_reject="journal_post_rejected",
        skip_lock_date_check=skip_lock_date_check,
    )

    payload_hash = _compute_payload_hash(
        business_id=business.id,
        effective_date=effective_date,
        description=description,
        entry_role=entry_role,
        rule_code=rule_code,
        source_type=source_type,
        source_id=source_id,
        resolved_lines=resolved,
    )

    if clean_idem is not None:
        existing = JournalEntry.objects.filter(
            business=business, idempotency_key=clean_idem
        ).first()
        if existing is not None:
            if existing.payload_hash == payload_hash and existing.status in (
                JournalEntry.STATUS_POSTED,
                JournalEntry.STATUS_REVERSED,
            ):
                return existing
            _reject(
                event_type="journal_idempotency_conflict",
                business=business,
                actor=actor,
                message="کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.",
                resource_type="JournalEntry",
                resource_id=str(existing.pk),
                details={"idempotency_key": clean_idem},
                ip_address=ip_address,
            )

    with transaction.atomic():
        if clean_idem is not None:
            existing_locked = (
                JournalEntry.objects.select_for_update()
                .filter(business=business, idempotency_key=clean_idem)
                .first()
            )
            if existing_locked is not None:
                if existing_locked.payload_hash == payload_hash:
                    return existing_locked
                raise ValidationError("کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.")

        if draft_entry is not None:
            entry = JournalEntry.objects.select_for_update().get(pk=draft_entry.pk)
            if entry.business_id != business.id:
                raise ValidationError("سند متعلق به این کسب‌وکار نیست.")
            if entry.status != JournalEntry.STATUS_DRAFT:
                raise ValidationError("فقط سند پیش‌نویس را می‌توان قطعی ثبت کرد.")
            entry.fiscal_year = fy
            entry.effective_date = effective_date
            entry.description = (description or "").strip()
            entry.source_type = source_type
            entry.source_id = source_id
            entry.entry_role = entry_role
            entry.rule_code = rule_code
            entry.generation = generation
            entry.idempotency_key = clean_idem
            entry.payload_hash = payload_hash
            entry.save()
            JournalLine.objects.filter(journal_entry=entry).delete()
        else:
            entry = JournalEntry.objects.create(
                business=business,
                fiscal_year=fy,
                number=None,
                effective_date=effective_date,
                posted_at=None,
                description=(description or "").strip(),
                status=JournalEntry.STATUS_DRAFT,
                source_type=source_type,
                source_id=source_id,
                entry_role=entry_role,
                rule_code=rule_code,
                generation=generation,
                idempotency_key=clean_idem,
                payload_hash=payload_hash,
                created_by=actor,
            )

        JournalLine.objects.bulk_create(
            [
                JournalLine(
                    journal_entry=entry,
                    line_no=idx,
                    account=acc,
                    debit=debit,
                    credit=credit,
                    description=desc,
                    dimension_type=dim_type,
                    dimension_id=dim_id,
                    rule_code=l_rule,
                )
                for idx, (acc, debit, credit, desc, dim_type, dim_id, l_rule) in enumerate(
                    resolved, start=1
                )
            ]
        )

        # Allocate sequential number as the LAST lock right before commit (Section 5.2 step 6)
        allocated_number = DocumentCounter.next_number(business.id, "journal", fy.id)
        entry.number = allocated_number
        entry.status = JournalEntry.STATUS_POSTED
        entry.posted_at = timezone.now()
        entry.posted_by = actor
        entry.save(update_fields=["number", "status", "posted_at", "posted_by"])

        record_audit_event(
            event_type="journal_posted",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="JournalEntry",
            resource_id=str(entry.pk),
            details={
                "number": entry.number,
                "fiscal_year_id": fy.id,
                "effective_date": entry.effective_date.isoformat(),
                "rule_code": entry.rule_code,
            },
            ip_address=ip_address,
        )

    return entry


def reverse_journal_entry(
    *,
    entry: JournalEntry,
    effective_date: datetime.date,
    reason: str,
    actor: User,
    ip_address: str | None = None,
    _domain_call: bool = False,
) -> JournalEntry:
    """Create a full balanced reversal for a posted JournalEntry (Section 5.3 & T-14)."""
    business = entry.business
    require_business_permission(
        actor,
        business,
        PERM_REVERSE_DOCUMENT,
        resource_type="JournalEntry",
        resource_id=str(entry.pk),
        ip_address=ip_address,
        action_label="reverse_journal_entry",
    )

    if entry.source_type and not _domain_call:
        _reject(
            event_type="journal_reverse_rejected",
            business=business,
            actor=actor,
            message=f"این سند از {entry.source_type} ساخته شده؛ معکوس را از صفحهٔ همان سند انجام دهید.",
            resource_type="JournalEntry",
            resource_id=str(entry.pk),
            details={"source_type": entry.source_type, "source_id": entry.source_id},
            ip_address=ip_address,
        )

    clean_reason = (reason or "").strip()
    if not clean_reason:
        _reject(
            event_type="journal_reverse_rejected",
            business=business,
            actor=actor,
            message="ذکر دلیل معکوس‌کردن سند الزامی است.",
            resource_type="JournalEntry",
            resource_id=str(entry.pk),
            ip_address=ip_address,
        )

    if entry.status != JournalEntry.STATUS_POSTED:
        _reject(
            event_type="journal_reverse_rejected",
            business=business,
            actor=actor,
            message="فقط سند قطعی و معکوس‌نشده قابل معکوس‌کردن است.",
            resource_type="JournalEntry",
            resource_id=str(entry.pk),
            ip_address=ip_address,
        )

    if effective_date < entry.effective_date:
        _reject(
            event_type="journal_reverse_rejected",
            business=business,
            actor=actor,
            message="تاریخ سند معکوس نمی‌تواند پیش از تاریخ سند اصلی باشد.",
            resource_type="JournalEntry",
            resource_id=str(entry.pk),
            ip_address=ip_address,
        )

    if business.lock_date is not None and effective_date <= business.lock_date:
        _reject(
            event_type="journal_reverse_rejected",
            business=business,
            actor=actor,
            message="تاریخ سند معکوس در بازه قفل‌شده قرار دارد.",
            resource_type="JournalEntry",
            resource_id=str(entry.pk),
            ip_address=ip_address,
        )

    reversal_fy = FiscalYear.objects.filter(
        business=business,
        start_date__lte=effective_date,
        end_date__gte=effective_date,
    ).first()
    if reversal_fy is None or reversal_fy.status != FiscalYear.STATUS_OPEN:
        _reject(
            event_type="journal_reverse_rejected",
            business=business,
            actor=actor,
            message="سال مالی باز متناظر با تاریخ معکوس یافت نشد.",
            resource_type="JournalEntry",
            resource_id=str(entry.pk),
            ip_address=ip_address,
        )

    with transaction.atomic():
        locked_orig = JournalEntry.objects.select_for_update().get(pk=entry.pk)
        if locked_orig.status != JournalEntry.STATUS_POSTED:
            raise ValidationError("سند پیش‌تر معکوس شده یا قطعی نیست.")

        orig_lines = list(locked_orig.lines.select_related("account").order_by("line_no", "id"))
        if not orig_lines:
            raise ValidationError("سند اصلی فاقد ردیف است.")

        reversal = JournalEntry.objects.create(
            business=business,
            fiscal_year=reversal_fy,
            number=None,
            effective_date=effective_date,
            posted_at=None,
            description=f"معکوس سند شماره {locked_orig.number}: {clean_reason}",
            status=JournalEntry.STATUS_DRAFT,
            source_type=locked_orig.source_type,
            source_id=locked_orig.source_id,
            entry_role=JournalEntry.ROLE_REVERSAL,
            rule_code=locked_orig.rule_code,
            generation=locked_orig.generation,
            reversed_entry=locked_orig,
            created_by=actor,
        )

        JournalLine.objects.bulk_create(
            [
                JournalLine(
                    journal_entry=reversal,
                    line_no=line.line_no,
                    account=line.account,
                    debit=line.credit,
                    credit=line.debit,
                    description=line.description,
                    dimension_type=line.dimension_type,
                    dimension_id=line.dimension_id,
                    rule_code=line.rule_code,
                )
                for line in orig_lines
            ]
        )

        # Mark original reversed without editing its lines or reusing its number
        locked_orig.status = JournalEntry.STATUS_REVERSED
        locked_orig.save(update_fields=["status"])

        allocated_number = DocumentCounter.next_number(business.id, "journal", reversal_fy.id)
        reversal.number = allocated_number
        reversal.status = JournalEntry.STATUS_POSTED
        reversal.posted_at = timezone.now()
        reversal.posted_by = actor
        reversal.save(update_fields=["number", "status", "posted_at", "posted_by"])

        record_audit_event(
            event_type="journal_reversed",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="JournalEntry",
            resource_id=str(locked_orig.pk),
            details={
                "original_number": locked_orig.number,
                "reversal_entry_id": reversal.pk,
                "reversal_number": reversal.number,
                "reason": clean_reason,
            },
            ip_address=ip_address,
        )

    entry.refresh_from_db()
    return reversal


def next_closing_generation(business: Business, fiscal_year: FiscalYear) -> int:
    """Return sequential closing generation for reopen + re-close cycles."""
    max_close = (
        JournalEntry.objects.filter(
            business=business,
            source_type="fiscal_year_close",
            source_id=fiscal_year.id,
            entry_role=JournalEntry.ROLE_CLOSING,
        ).aggregate(m=Max("generation"))["m"]
        or 0
    )
    return int(max_close) + 1


def post_closing_entry_p19(
    *,
    business: Business,
    fiscal_year: FiscalYear,
    generation: int,
    actor: User,
    ip_address: str | None = None,
) -> JournalEntry | None:
    """P-19: Close temporary accounts (groups 4, 5, 6) via 3104 into destination equity account (3103)."""
    require_business_permission(
        actor,
        business,
        PERM_LOCK_AND_CLOSE,
        resource_type="FiscalYear",
        resource_id=str(fiscal_year.pk),
        ip_address=ip_address,
        action_label="post_closing_entry_p19",
    )

    summary_acc = Account.objects.filter(
        business=business, code="3104", is_postable=True, is_active=True
    ).first()
    if summary_acc is None:
        raise ValidationError("حساب خلاصه سود و زیان (۳۱۰۴) یافت نشد یا غیرفعال است.")

    dest_code = business.default_closing_equity_account_code or "3103"
    dest_acc = Account.objects.filter(
        business=business, code=dest_code, is_postable=True, is_active=True
    ).first()
    if dest_acc is None:
        raise ValidationError(f"حساب مقصد سود و زیان ({dest_code}) یافت نشد یا غیرفعال است.")

    agg_rows = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
            account__code__regex=r"^[456]",
        )
        .values("account_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
        .order_by("account_id")
    )

    acc_map = {
        a.id: a
        for a in Account.objects.filter(
            business=business, id__in=[r["account_id"] for r in agg_rows]
        ).order_by("code")
    }

    temp_lines: list[JournalLineInput] = []
    credit_pool = 0  # total revenue/credit balances being debited to close
    debit_pool = 0   # total expense/cogs/debit balances being credited to close

    # Sort deterministically by account code
    for row in sorted(agg_rows, key=lambda r: acc_map[r["account_id"]].code):
        acc = acc_map[row["account_id"]]
        net_debit = int(row["d"] or 0) - int(row["c"] or 0)
        if net_debit == 0:
            continue
        if net_debit < 0:
            amt = -net_debit
            credit_pool += amt
            temp_lines.append(
                JournalLineInput(
                    account=acc,
                    debit=amt,
                    description=f"بستن حساب موقت {acc.code} ({fiscal_year.name})",
                    rule_code="P-19",
                )
            )
        else:
            amt = net_debit
            debit_pool += amt
            temp_lines.append(
                JournalLineInput(
                    account=acc,
                    credit=amt,
                    description=f"بستن حساب موقت {acc.code} ({fiscal_year.name})",
                    rule_code="P-19",
                )
            )

    if not temp_lines:
        return None

    lines: list[JournalLineInput] = list(temp_lines)
    if credit_pool > 0:
        lines.append(
            JournalLineInput(
                account=summary_acc,
                credit=credit_pool,
                description=f"بستن درآمدها به خلاصه سود و زیان ({fiscal_year.name})",
                rule_code="P-19",
            )
        )
    if debit_pool > 0:
        lines.append(
            JournalLineInput(
                account=summary_acc,
                debit=debit_pool,
                description=f"بستن بهای تمام‌شده و هزینه‌ها به خلاصه سود و زیان ({fiscal_year.name})",
                rule_code="P-19",
            )
        )

    net_profit = credit_pool - debit_pool
    if net_profit > 0:
        lines.append(
            JournalLineInput(
                account=summary_acc,
                debit=net_profit,
                description=f"انتقال سود خالص {fiscal_year.name} به {dest_acc.code}",
                rule_code="P-19",
            )
        )
        lines.append(
            JournalLineInput(
                account=dest_acc,
                credit=net_profit,
                description=f"سود خالص منتقل‌شده از {fiscal_year.name}",
                rule_code="P-19",
            )
        )
    elif net_profit < 0:
        loss = -net_profit
        lines.append(
            JournalLineInput(
                account=dest_acc,
                debit=loss,
                description=f"زیان خالص منتقل‌شده از {fiscal_year.name}",
                rule_code="P-19",
            )
        )
        lines.append(
            JournalLineInput(
                account=summary_acc,
                credit=loss,
                description=f"بستن زیان خالص {fiscal_year.name} به {dest_acc.code}",
                rule_code="P-19",
            )
        )

    return post_journal_entry(
        business=business,
        effective_date=fiscal_year.end_date,
        description=f"سند بستن حساب‌های موقت سال مالی {fiscal_year.name} (P-19)",
        lines=lines,
        actor=actor,
        fiscal_year=fiscal_year,
        source_type="fiscal_year_close",
        source_id=fiscal_year.id,
        entry_role=JournalEntry.ROLE_CLOSING,
        rule_code="P-19",
        generation=generation,
        is_manual=False,
        ip_address=ip_address,
        skip_lock_date_check=True,
    )


def post_opening_carryforward_entry_p20(
    *,
    business: Business,
    closed_fiscal_year: FiscalYear,
    next_fiscal_year: FiscalYear,
    generation: int,
    actor: User,
    ip_address: str | None = None,
) -> JournalEntry | None:
    """P-20: Carry forward permanent account balances (groups 1, 2, 3) with exact dimensions into next_fiscal_year."""
    require_business_permission(
        actor,
        business,
        PERM_LOCK_AND_CLOSE,
        resource_type="FiscalYear",
        resource_id=str(next_fiscal_year.pk),
        ip_address=ip_address,
        action_label="post_opening_carryforward_entry_p20",
    )

    agg_rows = (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__fiscal_year=closed_fiscal_year,
            journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
            account__code__regex=r"^[123]",
        )
        .values("account_id", "dimension_type", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    )

    acc_map = {
        a.id: a
        for a in Account.objects.filter(
            business=business, id__in={r["account_id"] for r in agg_rows}
        )
    }

    sorted_rows = sorted(
        agg_rows,
        key=lambda r: (
            acc_map[r["account_id"]].code,
            r["dimension_type"] or "",
            r["dimension_id"] or 0,
        ),
    )

    lines: list[JournalLineInput] = []
    for row in sorted_rows:
        acc = acc_map[row["account_id"]]
        net_debit = int(row["d"] or 0) - int(row["c"] or 0)
        if net_debit == 0:
            continue
        dim_type = row["dimension_type"] or Account.DIM_NONE
        dim_id = row["dimension_id"]
        if net_debit > 0:
            lines.append(
                JournalLineInput(
                    account=acc,
                    debit=net_debit,
                    description=f"نقل مانده افتتاحیه {acc.code} از {closed_fiscal_year.name}",
                    dimension_type=dim_type,
                    dimension_id=dim_id,
                    rule_code="P-20",
                )
            )
        else:
            lines.append(
                JournalLineInput(
                    account=acc,
                    credit=-net_debit,
                    description=f"نقل مانده افتتاحیه {acc.code} از {closed_fiscal_year.name}",
                    dimension_type=dim_type,
                    dimension_id=dim_id,
                    rule_code="P-20",
                )
            )

    if not lines:
        return None

    return post_journal_entry(
        business=business,
        effective_date=next_fiscal_year.start_date,
        description=f"سند افتتاحیه انتقالی از سال مالی {closed_fiscal_year.name} (P-20)",
        lines=lines,
        actor=actor,
        fiscal_year=next_fiscal_year,
        source_type="fiscal_year_open",
        source_id=next_fiscal_year.id,
        entry_role=JournalEntry.ROLE_OPENING,
        rule_code="P-20",
        generation=generation,
        is_manual=False,
        ip_address=ip_address,
    )

"""Treasury domain services: FinancialAccount, Negative Cash Guard, P-03, P-08..P-14, P-18, P-22..P-24."""

from __future__ import annotations

import datetime
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.commerce.models import Invoice, OpeningPartyBalance, Party
from apps.commerce.services import InvoiceLineInput, mark_party_role, post_invoice
from apps.core.idempotency import acquire_idempotency_slot, complete_idempotency_slot
from apps.core.locking import acquire_posting_locks
from apps.core.member_limits import check_financial_account_allowed
from apps.core.models import AuditEvent, Business, DocumentCounter, SettingChange, User
from apps.core.permissions import (
    PERM_ADD_ACCOUNT,
    PERM_CHANGE_NEGATIVE_POLICY,
    PERM_MANUAL_JOURNAL,
    PERM_OWNER_EQUITY,
    PERM_POST_DOCUMENT,
    PERM_REVERSE_DOCUMENT,
)
from apps.core.services import record_audit_event, require_business_permission
from apps.core.types import format_jalali, normalize_digits
from apps.inventory.models import Item, StockBalance, StockMovement, Warehouse
from apps.inventory.services import (
    ensure_default_warehouse,
    ensure_stock_balance_row,
    lock_stock_balances_for_items,
    record_opening_stock_movement,
    reverse_stock_movements_for_source,
)
from apps.inventory.source_types import SRC_OPENING_BATCH
from apps.ledger.coa import CLOSING_ONLY_ACCOUNT_CODES, CONTROL_ACCOUNT_CODES
from apps.ledger.models import Account, FiscalYear, JournalEntry
from apps.ledger.services import (
    JournalLineInput,
    post_journal_entry,
    reverse_journal_entry,
    verify_source_parity,
)
from apps.treasury.allocations import (  # noqa: F401
    allocate_amount,
    ensure_no_active_allocations_on_invoice,
    get_invoice_open_balance,
    get_opening_balance_open_amount,
    get_party_unused_credit_1104,
    get_party_unused_debit_2101,
    get_source_remaining_capacity,
    list_party_credit_sources,
    release_allocation,
    suggest_fifo_allocations,
)
from apps.treasury.models import (
    Allocation,
    CashMovement,
    CashTransaction,
    FinancialAccount,
    OpeningBatch,
    OpeningBatchLine,
    PartyAdjustment,
)


@dataclass(frozen=True)
class OpeningLineInput:
    """Typed input for a single OpeningBatchLine."""

    line_kind: str
    direction: str = OpeningBatchLine.DIR_DEBIT
    amount_rial: int = 0
    financial_account: FinancialAccount | int | None = None
    party: Party | int | None = None
    party_account_code: str = ""
    item: Item | int | None = None
    warehouse: Warehouse | int | None = None
    qty_milli: int = 0
    account: Account | str | int | None = None
    description: str = ""


def get_financial_account_balance(
    fa: FinancialAccount, *, bucket: str = CashMovement.BUCKET_SETTLED
) -> int:
    """Compute current net balance of a FinancialAccount in a given bucket."""
    qs = CashMovement.objects.filter(
        business_id=fa.business_id, financial_account=fa, bucket=bucket
    )
    in_sum = int(
        qs.filter(direction=CashMovement.DIR_IN).aggregate(s=Sum("amount_rial"))["s"] or 0
    )
    out_sum = int(
        qs.filter(direction=CashMovement.DIR_OUT).aggregate(s=Sum("amount_rial"))["s"] or 0
    )
    return in_sum - out_sum


def check_cash_outflow_balance(
    *,
    financial_account: FinancialAccount,
    bucket: str,
    effective_date: datetime.date,
    outbound_amount: int,
) -> dict[str, Any]:
    """Verify min end-of-day balance across all dates >= effective_date in 2 SQL queries (Fix-15)."""
    from django.db import connection
    from django.db.models import BigIntegerField, Case, F, When
    from django.db.models.functions import Coalesce

    pre_agg = CashMovement.objects.filter(
        business_id=financial_account.business_id,
        financial_account=financial_account,
        bucket=bucket,
        effective_date__lt=effective_date,
    ).aggregate(
        net=Coalesce(
            Sum(
                Case(
                    When(direction=CashMovement.DIR_IN, then=F("amount_rial")),
                    default=-F("amount_rial"),
                    output_field=BigIntegerField(),
                )
            ),
            0,
        )
    )
    balance_before = int(pre_agg["net"] or 0)

    with connection.cursor() as cur:
        cur.execute(
            """
            WITH daily AS (
                SELECT effective_date,
                       SUM(CASE WHEN direction = 'in' THEN amount_rial ELSE -amount_rial END) AS day_net
                FROM treasury_cashmovement
                WHERE business_id = %s AND financial_account_id = %s AND bucket = %s AND effective_date >= %s
                GROUP BY effective_date
            )
            SELECT effective_date,
                   SUM(day_net) OVER (ORDER BY effective_date ASC) AS cum_net
            FROM daily
            ORDER BY effective_date ASC
            """,
            [financial_account.business_id, financial_account.id, bucket, effective_date],
        )
        daily_rows = cur.fetchall()

    if daily_rows and daily_rows[0][0] == effective_date:
        min_eod_before = balance_before + int(daily_rows[0][1])
    else:
        min_eod_before = balance_before

    first_negative_date: datetime.date | None = (
        effective_date if (min_eod_before - outbound_amount) < 0 else None
    )

    for dt, cum_net in daily_rows:
        eod = balance_before + int(cum_net)
        if eod < min_eod_before:
            min_eod_before = eod
        if first_negative_date is None and (eod - outbound_amount) < 0:
            first_negative_date = dt

    min_eod_after = min_eod_before - outbound_amount
    return {
        "min_eod_before": min_eod_before,
        "min_eod_after": min_eod_after,
        "would_go_negative": min_eod_after < 0,
        "first_negative_date": first_negative_date,
    }


def create_financial_account(
    *,
    business: Business,
    account_type: str,
    name: str,
    actor: User,
    account_number: str = "",
    negative_balance_policy: str = FinancialAccount.NEG_BLOCK,
    ip_address: str | None = None,
    is_petty_cash: bool = False,
    holder_name: str = "",
) -> FinancialAccount:
    """Create a Cash or Bank FinancialAccount (batch 5-B: a cash box may be a petty-cash box)."""
    require_business_permission(
        actor,
        business,
        PERM_ADD_ACCOUNT,
        resource_type="FinancialAccount",
        ip_address=ip_address,
        action_label="create_financial_account",
    )

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValidationError("نام صندوق/حساب بانکی الزامی است.")
    if account_type not in (FinancialAccount.TYPE_CASH, FinancialAccount.TYPE_BANK):
        raise ValidationError("نوع حساب مالی نامعتبر است.")
    if negative_balance_policy not in (
        FinancialAccount.NEG_BLOCK,
        FinancialAccount.NEG_ALLOW_WITH_WARNING,
    ):
        raise ValidationError("سیاست مانده منفی نامعتبر است.")

    with transaction.atomic():
        fa = FinancialAccount.objects.create(
            business=business,
            account_type=account_type,
            name=clean_name,
            account_number=(account_number or "").strip(),
            negative_balance_policy=negative_balance_policy,
            is_active=True,
            is_petty_cash=bool(is_petty_cash) and account_type == FinancialAccount.TYPE_CASH,
            holder_name=(holder_name or "").strip()[:150] if is_petty_cash else "",
        )
        record_audit_event(
            event_type="financial_account_created",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="FinancialAccount",
            resource_id=str(fa.pk),
            details={"name": fa.name, "account_type": fa.account_type},
            ip_address=ip_address,
        )
    return fa


def update_financial_account_negative_policy(
    *,
    financial_account: FinancialAccount,
    negative_balance_policy: str,
    reason: str,
    actor: User,
    ip_address: str | None = None,
) -> SettingChange | None:
    """Update FinancialAccount.negative_balance_policy (manager only, mandatory reason, T-21 live cash check)."""
    require_business_permission(
        actor,
        financial_account.business,
        PERM_CHANGE_NEGATIVE_POLICY,
        resource_type="FinancialAccount",
        resource_id=str(financial_account.pk),
        ip_address=ip_address,
        action_label="update_financial_account_negative_policy",
    )

    clean_reason = (reason or "").strip()
    if not clean_reason:
        record_audit_event(
            event_type="financial_account_policy_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=financial_account.business,
            actor=actor,
            resource_type="FinancialAccount",
            resource_id=str(financial_account.pk),
            details={"error": "دلیل تغییر سیاست الزامی است."},
            ip_address=ip_address,
        )
        raise ValidationError({"reason": "ذکر دلیل تغییر سیاست الزامی است."})

    if negative_balance_policy not in (
        FinancialAccount.NEG_BLOCK,
        FinancialAccount.NEG_ALLOW_WITH_WARNING,
    ):
        raise ValidationError("سیاست مانده منفی نامعتبر است.")

    if financial_account.negative_balance_policy == negative_balance_policy:
        return None

    with transaction.atomic():
        locked = FinancialAccount.objects.select_for_update().get(pk=financial_account.pk)
        old_val = locked.negative_balance_policy
        current_bal = get_financial_account_balance(locked, bucket=CashMovement.BUCKET_SETTLED)
        has_neg_warning = (
            negative_balance_policy == FinancialAccount.NEG_BLOCK and current_bal < 0
        )

        locked.negative_balance_policy = negative_balance_policy
        locked.save(update_fields=["negative_balance_policy", "updated_at"])

        change = SettingChange.objects.create(
            business=locked.business,
            actor=actor,
            setting_key=f"financial_account:{locked.id}:negative_balance_policy",
            old_value=old_val,
            new_value=negative_balance_policy,
            reason=clean_reason,
        )
        details: dict[str, Any] = {
            "name": locked.name,
            "old": old_val,
            "new": negative_balance_policy,
            "reason": clean_reason,
            "current_balance": current_bal,
        }
        if has_neg_warning:
            details["warning"] = "مانده فعلی حساب منفی است؛ پرداخت‌های بعدی مسدود می‌شوند."
        record_audit_event(
            event_type="financial_account_policy_changed",
            status=AuditEvent.STATUS_SUCCESS,
            business=locked.business,
            actor=actor,
            resource_type="FinancialAccount",
            resource_id=str(locked.pk),
            flags=["negative_cash"] if has_neg_warning else [],
            details=details,
            ip_address=ip_address,
        )

    financial_account.refresh_from_db()
    return change


def _coerce_opening_line(item: OpeningLineInput | dict) -> OpeningLineInput:
    if isinstance(item, OpeningLineInput):
        return item
    if isinstance(item, dict):
        return OpeningLineInput(**item)
    raise TypeError(f"Unsupported opening line type: {type(item).__name__}")


def _resolve_opening_lines(
    business: Business, raw_lines: Iterable[OpeningLineInput | dict]
) -> list[dict]:
    coerced = [_coerce_opening_line(item) for item in raw_lines]
    if not coerced:
        raise ValidationError("سند افتتاحیه باید دست‌کم یک ردیف داشته باشد.")

    default_wh = None
    resolved: list[dict] = []

    for idx, line in enumerate(coerced, start=1):
        if isinstance(line.amount_rial, (float, bool)) or not isinstance(
            line.amount_rial, int
        ):
            raise TypeError("amount_rial must be integer Rials")
        if line.amount_rial <= 0:
            raise ValidationError(f"ردیف {idx}: مبلغ باید بزرگ‌تر از صفر باشد.")
        if line.direction not in (
            OpeningBatchLine.DIR_DEBIT,
            OpeningBatchLine.DIR_CREDIT,
        ):
            raise ValidationError(f"ردیف {idx}: ماهیت نامعتبر است.")

        if line.line_kind == OpeningBatchLine.KIND_CASH_BANK:
            fa = (
                line.financial_account
                if isinstance(line.financial_account, FinancialAccount)
                else FinancialAccount.objects.filter(
                    business=business, pk=line.financial_account
                ).first()
            )
            if fa is None or fa.business_id != business.id or not fa.is_active:
                raise ValidationError(f"ردیف {idx}: صندوق/بانک فعال یافت نشد.")
            if line.direction != OpeningBatchLine.DIR_DEBIT:
                raise ValidationError(
                    f"ردیف {idx}: ماندهٔ اول دورهٔ صندوق یا بانک باید بدهکار باشد."
                )
            resolved.append(
                {
                    "line_no": idx,
                    "line_kind": line.line_kind,
                    "financial_account": fa,
                    "direction": line.direction,
                    "amount_rial": line.amount_rial,
                    "description": (line.description or fa.name).strip(),
                }
            )
        elif line.line_kind == OpeningBatchLine.KIND_PARTY:
            party = (
                line.party
                if isinstance(line.party, Party)
                else Party.objects.filter(business=business, pk=line.party).first()
            )
            if party is None or party.business_id != business.id or not party.is_active:
                raise ValidationError(f"ردیف {idx}: شخص فعال یافت نشد.")
            if line.party_account_code not in (
                OpeningPartyBalance.ACC_AR,
                OpeningPartyBalance.ACC_AP,
            ):
                raise ValidationError(
                    f"ردیف {idx}: کد حساب شخص باید ۱۱۰۴ یا ۲۱۰۱ باشد."
                )
            resolved.append(
                {
                    "line_no": idx,
                    "line_kind": line.line_kind,
                    "party": party,
                    "party_account_code": line.party_account_code,
                    "direction": line.direction,
                    "amount_rial": line.amount_rial,
                    "description": (line.description or party.name).strip(),
                }
            )
        elif line.line_kind == OpeningBatchLine.KIND_INVENTORY:
            item_obj = (
                line.item
                if isinstance(line.item, Item)
                else Item.objects.filter(business=business, pk=line.item).first()
            )
            if (
                item_obj is None
                or item_obj.business_id != business.id
                or item_obj.item_type != Item.TYPE_GOODS
                or not item_obj.is_active
            ):
                raise ValidationError(f"ردیف {idx}: کالای فعال یافت نشد.")
            if isinstance(line.qty_milli, (float, bool)) or not isinstance(
                line.qty_milli, int
            ):
                raise TypeError("qty_milli must be integer")
            if line.qty_milli <= 0:
                raise ValidationError(f"ردیف {idx}: تعداد کالا باید مثبت باشد.")
            if item_obj.is_integer_only and line.qty_milli % 1000 != 0:
                raise ValidationError(
                    f"ردیف {idx}: کالای «{item_obj.name}» فقط تعداد صحیح می‌پذیرد."
                )
            if line.direction != OpeningBatchLine.DIR_DEBIT:
                raise ValidationError(
                    f"ردیف {idx}: ماندهٔ اول دورهٔ موجودی کالا باید بدهکار باشد."
                )
            if line.warehouse is None:
                if default_wh is None:
                    default_wh = ensure_default_warehouse(business)
                wh = default_wh
            elif isinstance(line.warehouse, Warehouse):
                wh = line.warehouse
            else:
                wh = Warehouse.objects.filter(
                    business=business, pk=line.warehouse
                ).first()
            if wh is None or wh.business_id != business.id or not wh.is_active:
                raise ValidationError(f"ردیف {idx}: انبار فعال یافت نشد.")
            resolved.append(
                {
                    "line_no": idx,
                    "line_kind": line.line_kind,
                    "item": item_obj,
                    "warehouse": wh,
                    "qty_milli": line.qty_milli,
                    "direction": line.direction,
                    "amount_rial": line.amount_rial,
                    "description": (line.description or item_obj.name).strip(),
                }
            )
        elif line.line_kind == OpeningBatchLine.KIND_OTHER_ACCOUNT:
            if isinstance(line.account, Account):
                acc = line.account
            elif isinstance(line.account, int) and not isinstance(line.account, bool):
                acc = Account.objects.filter(business=business, pk=line.account).first()
            else:
                acc = Account.objects.filter(
                    business=business, code=str(line.account)
                ).first()
            if acc is None or acc.business_id != business.id or not acc.is_active or not acc.is_postable:
                raise ValidationError(f"ردیف {idx}: حساب معین فعال یافت نشد.")
            if (
                acc.code in CONTROL_ACCOUNT_CODES
                or acc.code in CLOSING_ONLY_ACCOUNT_CODES
                or acc.control_dimension_type != Account.DIM_NONE
            ):
                raise ValidationError(
                    f"ردیف {idx}: حساب کنترلی ({acc.code}) باید از طریق بخش اختصاصی خود وارد شود."
                )
            resolved.append(
                {
                    "line_no": idx,
                    "line_kind": line.line_kind,
                    "account": acc,
                    "direction": line.direction,
                    "amount_rial": line.amount_rial,
                    "description": (line.description or acc.name).strip(),
                }
            )
        else:
            raise ValidationError(f"ردیف {idx}: نوع ردیف اطلاعات اول دوره نامعتبر است.")

    return resolved


def preview_opening_balance(
    *,
    business: Business,
    lines: Iterable[OpeningLineInput | dict],
) -> dict[str, object]:
    """Compute pre-post debit/credit totals and equity balancing offset (3101)."""
    resolved = _resolve_opening_lines(business, lines)
    total_debit = sum(
        r["amount_rial"] for r in resolved if r["direction"] == OpeningBatchLine.DIR_DEBIT
    )
    total_credit = sum(
        r["amount_rial"] for r in resolved if r["direction"] == OpeningBatchLine.DIR_CREDIT
    )
    diff = total_debit - total_credit
    if diff > 0:
        balancing_direction = OpeningBatchLine.DIR_CREDIT
        balancing_amount = diff
    elif diff < 0:
        balancing_direction = OpeningBatchLine.DIR_DEBIT
        balancing_amount = -diff
    else:
        balancing_direction = None
        balancing_amount = 0

    return {
        "equity_account_code": business.default_opening_account_code,
        "total_debit": total_debit,
        "total_credit": total_credit,
        "balancing_direction": balancing_direction,
        "balancing_amount": balancing_amount,
        "balanced_total": max(total_debit, total_credit),
        "lines": resolved,
    }


def post_opening_balance(
    *,
    business: Business,
    effective_date: datetime.date,
    lines: Iterable[OpeningLineInput | dict],
    actor: User,
    description: str = "سند افتتاحیه شروع کار",
    ip_address: str | None = None,
) -> OpeningBatch:
    """Post unified P-18 OpeningBalance atomically with CashMovement, StockMovement, OpeningPartyBalance, and JournalEntry."""
    require_business_permission(
        actor,
        business,
        PERM_MANUAL_JOURNAL,
        resource_type="OpeningBatch",
        ip_address=ip_address,
        action_label="post_opening_balance",
    )

    if OpeningBatch.objects.filter(
        business=business, status=OpeningBatch.STATUS_POSTED
    ).exists():
        record_audit_event(
            event_type="opening_balance_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="OpeningBatch",
            details={"error": "سند افتتاحیه شروع کار پیش‌تر برای این کسب‌وکار ثبت شده است."},
            ip_address=ip_address,
        )
        raise ValidationError("اطلاعات اول دوره پیش‌تر ثبت شده است.")

    if business.lock_date is not None and effective_date <= business.lock_date:
        raise ValidationError("تاریخ اول دوره در بازهٔ قفل‌شده قرار دارد.")

    fy = FiscalYear.objects.filter(
        business=business,
        start_date__lte=effective_date,
        end_date__gte=effective_date,
    ).first()
    if fy is None or fy.status != FiscalYear.STATUS_OPEN:
        raise ValidationError("سال مالی باز برای تاریخ اول دوره یافت نشد.")

    equity_code = business.default_opening_account_code
    equity_acc = Account.objects.filter(
        business=business, code=equity_code, is_active=True, is_postable=True
    ).first()
    if equity_acc is None:
        raise ValidationError(f"حساب مقابل اطلاعات اول دوره ({equity_code}) یافت نشد یا غیرفعال است.")

    preview = preview_opening_balance(business=business, lines=lines)
    resolved = preview["lines"]

    goods_pairs = sorted(
        {(r["item"].id, r["warehouse"].id, r["item"], r["warehouse"]) for r in resolved if r["line_kind"] == OpeningBatchLine.KIND_INVENTORY},
        key=lambda x: (x[0], x[1]),
    )
    fa_ids = sorted(
        {r["financial_account"].id for r in resolved if r["line_kind"] == OpeningBatchLine.KIND_CASH_BANK}
    )
    party_ids = sorted(
        {r["party"].id for r in resolved if r["line_kind"] == OpeningBatchLine.KIND_PARTY}
    )

    try:
        with transaction.atomic():
            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=fy.id,
                stock_items=[(it_id, wh_id) for it_id, wh_id, _, _ in goods_pairs],
                financial_account_ids=fa_ids,
                party_ids=party_ids,
            )
            locked_biz = Business.objects.get(pk=business.id)
            if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
                raise ValidationError("تاریخ اول دوره در بازهٔ قفل‌شده قرار دارد.")
            locked_fy = FiscalYear.objects.get(pk=fy.id)
            if locked_fy.status != FiscalYear.STATUS_OPEN:
                raise ValidationError("سال مالی باز برای تاریخ اول دوره یافت نشد.")
            if OpeningBatch.objects.filter(
                business=locked_biz, status=OpeningBatch.STATUS_POSTED
            ).exists():
                raise ValidationError("اطلاعات اول دوره پیش‌تر ثبت شده است.")

            batch = OpeningBatch.objects.create(
                business=business,
                fiscal_year=fy,
                effective_date=effective_date,
                description=(description or "سند افتتاحیه شروع کار").strip(),
                status=OpeningBatch.STATUS_DRAFT,
                equity_account_code=equity_code,
                created_by=actor,
            )

            journal_lines: list[JournalLineInput] = []

            for r in resolved:
                line_obj = OpeningBatchLine.objects.create(
                    batch=batch,
                    line_no=r["line_no"],
                    line_kind=r["line_kind"],
                    financial_account=r.get("financial_account"),
                    party=r.get("party"),
                    party_account_code=r.get("party_account_code", ""),
                    item=r.get("item"),
                    warehouse=r.get("warehouse"),
                    qty_milli=r.get("qty_milli", 0),
                    account=r.get("account"),
                    direction=r["direction"],
                    amount_rial=r["amount_rial"],
                    description=r["description"],
                )

                is_debit = r["direction"] == OpeningBatchLine.DIR_DEBIT
                debit_amt = r["amount_rial"] if is_debit else 0
                credit_amt = 0 if is_debit else r["amount_rial"]

                if r["line_kind"] == OpeningBatchLine.KIND_CASH_BANK:
                    fa = r["financial_account"]
                    CashMovement.objects.create(
                        business=business,
                        financial_account=fa,
                        bucket=CashMovement.BUCKET_SETTLED,
                        effective_date=effective_date,
                        direction=CashMovement.DIR_IN,
                        amount_rial=r["amount_rial"],
                        method=CashMovement.METHOD_OPENING,
                        source_type="opening_batch",
                        source_id=batch.id,
                        source_line_id=line_obj.id,
                    )
                    gl_code = "1101" if fa.account_type == FinancialAccount.TYPE_CASH else "1102"
                    dim_type = (
                        Account.DIM_CASH_ACCOUNT
                        if fa.account_type == FinancialAccount.TYPE_CASH
                        else Account.DIM_BANK_ACCOUNT
                    )
                    journal_lines.append(
                        JournalLineInput(
                            account=gl_code,
                            debit=debit_amt,
                            credit=credit_amt,
                            description=r["description"],
                            dimension_type=dim_type,
                            dimension_id=fa.id,
                            rule_code="P-18",
                        )
                    )
                elif r["line_kind"] == OpeningBatchLine.KIND_PARTY:
                    party = r["party"]
                    OpeningPartyBalance.objects.create(
                        business=business,
                        party=party,
                        account_code=r["party_account_code"],
                        direction=r["direction"],
                        amount_rial=r["amount_rial"],
                        effective_date=effective_date,
                        status=OpeningPartyBalance.STATUS_POSTED,
                        opening_batch_id=batch.id,
                    )
                    journal_lines.append(
                        JournalLineInput(
                            account=r["party_account_code"],
                            debit=debit_amt,
                            credit=credit_amt,
                            description=r["description"],
                            dimension_type=Account.DIM_PARTY,
                            dimension_id=party.id,
                            rule_code="P-18",
                        )
                    )
                elif r["line_kind"] == OpeningBatchLine.KIND_INVENTORY:
                    item_obj = r["item"]
                    wh_obj = r["warehouse"]
                    record_opening_stock_movement(
                        business=business,
                        item=item_obj,
                        warehouse=wh_obj,
                        effective_date=effective_date,
                        qty_milli=r["qty_milli"],
                        value_rial=r["amount_rial"],
                        source_type="opening_batch",
                        source_id=batch.id,
                        source_line_id=line_obj.id,
                        movement_type=StockMovement.TYPE_OPENING,
                        direction=StockMovement.DIR_IN,
                    )
                    journal_lines.append(
                        JournalLineInput(
                            account="1106",
                            debit=debit_amt,
                            credit=credit_amt,
                            description=r["description"],
                            dimension_type=Account.DIM_ITEM,
                            dimension_id=item_obj.id,
                            rule_code="P-18",
                        )
                    )
                elif r["line_kind"] == OpeningBatchLine.KIND_OTHER_ACCOUNT:
                    journal_lines.append(
                        JournalLineInput(
                            account=r["account"],
                            debit=debit_amt,
                            credit=credit_amt,
                            description=r["description"],
                            rule_code="P-18",
                        )
                    )

            bal_amount = int(preview["balancing_amount"])
            bal_dir = preview["balancing_direction"]
            if bal_amount > 0:
                journal_lines.append(
                    JournalLineInput(
                        account=equity_acc,
                        debit=bal_amount if bal_dir == OpeningBatchLine.DIR_DEBIT else 0,
                        credit=bal_amount if bal_dir == OpeningBatchLine.DIR_CREDIT else 0,
                        description="تراز افتتاحیه شروع کار",
                        rule_code="P-18",
                    )
                )

            je = post_journal_entry(
                business=business,
                effective_date=effective_date,
                description=batch.description,
                lines=journal_lines,
                actor=actor,
                fiscal_year=fy,
                source_type="opening_batch",
                source_id=batch.id,
                entry_role=JournalEntry.ROLE_OPENING,
                rule_code="P-18",
                is_manual=False,
                ip_address=ip_address,
            )

            batch.journal_entry = je
            batch.status = OpeningBatch.STATUS_POSTED
            batch.posted_by = actor
            batch.posted_at = timezone.now()
            batch.save(update_fields=["journal_entry", "status", "posted_by", "posted_at"])
            verify_source_parity(business, "opening_batch", batch.id)

            record_audit_event(
                event_type="opening_balance_posted",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="OpeningBatch",
                resource_id=str(batch.pk),
                details={"journal_entry_id": je.id, "journal_number": je.number},
                ip_address=ip_address,
            )
    except IntegrityError as exc:
        raise ValidationError("اطلاعات اول دوره پیش‌تر ثبت شده است.") from exc

    return batch


def reverse_opening_balance(
    *,
    batch: OpeningBatch,
    effective_date: datetime.date,
    reason: str,
    actor: User,
    ip_address: str | None = None,
    confirm_warnings: bool = False,
) -> OpeningBatch:
    """Atomically reverse a posted P-18 OpeningBatch and its Cash/Stock/Party subledgers."""
    business = batch.business
    require_business_permission(
        actor,
        business,
        PERM_REVERSE_DOCUMENT,
        resource_type="OpeningBatch",
        resource_id=str(batch.pk),
        ip_address=ip_address,
        action_label="reverse_opening_balance",
    )

    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValidationError("ذکر دلیل معکوس‌کردن الزامی است.")
    if batch.status != OpeningBatch.STATUS_POSTED:
        raise ValidationError("فقط اطلاعات اول دورهٔ ثبت قطعی‌شده را می‌توان معکوس کرد.")
    if effective_date < batch.effective_date:
        raise ValidationError("تاریخ معکوس نمی‌تواند پیش از تاریخ اول دوره باشد.")
    if business.lock_date is not None and effective_date <= business.lock_date:
        raise ValidationError("تاریخ معکوس در بازه قفل‌شده قرار دارد.")

    pre_lines = list(
        batch.lines.select_related("financial_account", "item", "warehouse").order_by(
            "line_no", "id"
        )
    )
    default_wh = ensure_default_warehouse(business)
    pre_stock = [
        (l.item_id, (l.warehouse_id or default_wh.id))
        for l in pre_lines
        if l.item_id is not None
    ]
    pre_fas = sorted({l.financial_account_id for l in pre_lines if l.financial_account_id is not None})
    pre_parties = sorted({l.party_id for l in pre_lines if l.party_id is not None})

    with transaction.atomic():
        acquire_posting_locks(
            business_id=business.id,
            fiscal_year_id=batch.fiscal_year_id,
            stock_items=pre_stock,
            financial_account_ids=pre_fas,
            party_ids=pre_parties,
            opening_batch_ids=[batch.id],
        )
        locked_biz = Business.objects.get(pk=business.id)
        locked_batch = OpeningBatch.objects.get(pk=batch.pk)
        if locked_batch.status != OpeningBatch.STATUS_POSTED:
            raise ValidationError("این دستهٔ اطلاعات اول دوره پیش‌تر معکوس شده است.")
        if effective_date < locked_batch.effective_date:
            raise ValidationError("تاریخ معکوس نمی‌تواند پیش از تاریخ اول دوره باشد.")
        if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
            raise ValidationError("تاریخ معکوس در بازه قفل‌شده قرار دارد.")

        lines = list(
            locked_batch.lines.select_related("financial_account", "item", "warehouse").order_by(
                "line_no", "id"
            )
        )

        # Review 2026-12-13: an opening party balance that is still settled
        # against invoices cannot vanish underneath those settlements.
        opb_ids = list(
            OpeningPartyBalance.objects.filter(
                business=business, opening_batch_id=locked_batch.id,
                status=OpeningPartyBalance.STATUS_POSTED,
            ).values_list("id", flat=True)
        )
        if opb_ids and Allocation.objects.filter(
            Q(target_type=Allocation.TARGET_OPENING_BALANCE, target_id__in=opb_ids)
            | Q(source_type=Allocation.SOURCE_OPENING_BALANCE_CREDIT, source_id__in=opb_ids),
            business=business, status=Allocation.STATUS_ACTIVE,
        ).exists():
            raise ValidationError(
                "ماندهٔ اول دورهٔ بعضی اشخاص هنوز با دریافت، پرداخت یا فاکتور تسویه شده است؛ "
                "اول آن تسویه‌ها را آزاد کنید."
            )
        # ...and taking the opening cash back out obeys the same negative
        # balance policy as any other outflow.
        out_by_fa: dict[int, tuple[FinancialAccount, int]] = {}
        for line in lines:
            if line.line_kind == OpeningBatchLine.KIND_CASH_BANK and line.financial_account is not None:
                fa_obj, amt = out_by_fa.get(line.financial_account_id, (line.financial_account, 0))
                out_by_fa[line.financial_account_id] = (fa_obj, amt + line.amount_rial)
        for fa_obj, amt in out_by_fa.values():
            chk = check_cash_outflow_balance(
                financial_account=fa_obj, bucket=CashMovement.BUCKET_SETTLED,
                effective_date=effective_date, outbound_amount=amt,
            )
            if chk["would_go_negative"]:
                msg = (
                    f"با برگرداندن اطلاعات اول دوره، ماندهٔ «{fa_obj.name}» در تاریخ "
                    f"{format_jalali(chk['first_negative_date'])} منفی می‌شود."
                )
                if fa_obj.negative_balance_policy == FinancialAccount.NEG_BLOCK or not confirm_warnings:
                    raise ValidationError(msg)

        inv_by_wh: dict[int, tuple[Warehouse, list[Item]]] = {}
        for line in lines:
            if line.line_kind == OpeningBatchLine.KIND_INVENTORY and line.item is not None:
                wh = line.warehouse or ensure_default_warehouse(business)
                if wh.id not in inv_by_wh:
                    inv_by_wh[wh.id] = (wh, [])
                inv_by_wh[wh.id][1].append(line.item)

        bal_by_wh: dict[int, dict[int, StockBalance]] = {}
        for wh_id, (wh, wh_items) in inv_by_wh.items():
            bal_by_wh[wh_id] = lock_stock_balances_for_items(
                business=business, warehouse=wh, items=wh_items
            )

        for wh_id, (wh, wh_items) in inv_by_wh.items():
            reverse_stock_movements_for_source(
                business=business,
                warehouse=wh,
                effective_date=effective_date,
                source_type=SRC_OPENING_BATCH,
                source_id=locked_batch.id,
                bal_map=bal_by_wh[wh_id],
                items=wh_items,
            )

        reverse_journal_entry(
            entry=locked_batch.journal_entry,
            effective_date=effective_date,
            reason=clean_reason,
            actor=actor,
            ip_address=ip_address,
            _domain_call=True,
        )

        for line in lines:
            if line.line_kind == OpeningBatchLine.KIND_CASH_BANK:
                CashMovement.objects.create(
                    business=business,
                    financial_account=line.financial_account,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_OUT,
                    amount_rial=line.amount_rial,
                    method=CashMovement.METHOD_OPENING,
                    source_type="opening_batch_reversal",
                    source_id=locked_batch.id,
                    source_line_id=line.id,
                )

        OpeningPartyBalance.objects.filter(
            business=business,
            opening_batch_id=locked_batch.id,
            status=OpeningPartyBalance.STATUS_POSTED,
        ).update(status=OpeningPartyBalance.STATUS_REVERSED)

        locked_batch.status = OpeningBatch.STATUS_REVERSED
        locked_batch.reversal_date = effective_date
        locked_batch.save(update_fields=["status", "reversal_date"])
        verify_source_parity(business, "opening_batch", locked_batch.id)

        record_audit_event(
            event_type="opening_balance_reversed",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="OpeningBatch",
            resource_id=str(locked_batch.pk),
            details={"reason": clean_reason},
            ip_address=ip_address,
        )

    batch.refresh_from_db()
    return batch


# ==============================================================================
# Stage 5: CashTransaction (P-08..P-14, P-22, P-23, P-24), P-03, and Reversal
# ==============================================================================


def _resolve_fa(business: Business, ref: FinancialAccount | int | None) -> FinancialAccount | None:
    if ref is None:
        return None
    if isinstance(ref, FinancialAccount):
        return ref if ref.business_id == business.id else None
    if isinstance(ref, int) and not isinstance(ref, bool):
        return FinancialAccount.objects.filter(business=business, pk=ref).first()
    return None


def _resolve_party_obj(business: Business, ref: Party | int | None) -> Party | None:
    if ref is None:
        return None
    if isinstance(ref, Party):
        return ref if ref.business_id == business.id else None
    if isinstance(ref, int) and not isinstance(ref, bool):
        return Party.objects.filter(business=business, pk=ref).first()
    return None


def _resolve_account_obj(business: Business, ref: Account | str | int | None) -> Account | None:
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


def _cash_gl_routing(
    business: Business, fa: FinancialAccount, *, tx_type: str, method: str
) -> tuple[str, str, str]:
    """Return (gl_code, dimension_type, bucket) for a FinancialAccount."""
    if fa.account_type == FinancialAccount.TYPE_CASH:
        if method == CashTransaction.METHOD_POS:
            raise ValidationError("روش کارت‌خوان (POS) فقط برای حساب بانکی مجاز است.")
        return "1101", Account.DIM_CASH_ACCOUNT, CashMovement.BUCKET_SETTLED

    # Bank account
    if tx_type == CashTransaction.TX_RECEIPT and method == CashTransaction.METHOD_POS:
        if business.pos_settlement_account_code == Business.POS_IN_TRANSIT:
            return "1103", Account.DIM_BANK_ACCOUNT, CashMovement.BUCKET_IN_TRANSIT
        return "1102", Account.DIM_BANK_ACCOUNT, CashMovement.BUCKET_SETTLED

    return "1102", Account.DIM_BANK_ACCOUNT, CashMovement.BUCKET_SETTLED


def _validate_cashtx_inputs(
    *,
    business: Business,
    tx_type: str,
    effective_date: datetime.date,
    amount_rial: int,
    fee_rial: int,
    method: str,
    free_direction: str,
    fa: FinancialAccount | None,
    dest_fa: FinancialAccount | None,
    party: Party | None,
    contra_account: Account | None,
) -> None:
    valid_types = {choice[0] for choice in CashTransaction.TX_TYPE_CHOICES}
    if tx_type not in valid_types:
        raise ValidationError("نوع سند دریافت و پرداخت نامعتبر است.")

    for val_name, val in (("amount_rial", amount_rial), ("fee_rial", fee_rial)):
        if isinstance(val, (float, bool)) or not isinstance(val, int):
            raise TypeError(f"{val_name} must be integer Rials")
    if amount_rial <= 0:
        raise ValidationError("مبلغ باید بزرگ‌تر از صفر باشد.")
    if fee_rial < 0:
        raise ValidationError("کارمزد نمی‌تواند منفی باشد.")
    if tx_type != CashTransaction.TX_TRANSFER and fee_rial != 0:
        raise ValidationError("کارمزد فقط در انتقال وجه مجاز است.")

    if tx_type != CashTransaction.TX_EXPENSE_ACCRUED:
        if fa is None or not fa.is_active:
            raise ValidationError("حساب مالی (صندوق/بانک) فعال الزامی است.")

    if tx_type == CashTransaction.TX_RECEIPT:
        if party is None or not party.is_active:
            raise ValidationError("برای دریافت، شخص فعال انتخاب کنید.")
        _cash_gl_routing(business, fa, tx_type=tx_type, method=method)

    elif tx_type == CashTransaction.TX_PAYMENT:
        if party is None or not party.is_active or party.is_system:
            raise ValidationError("برای پرداخت، شخص فعال انتخاب کنید.")

    elif tx_type == CashTransaction.TX_EXPENSE_CASH:
        if (
            contra_account is None
            or not contra_account.is_active
            or not contra_account.is_postable
            or not contra_account.code.startswith("61")
        ):
            raise ValidationError("حساب هزینهٔ فعال از گروه ۶۱ برای هزینهٔ نقدی الزامی است.")

    elif tx_type == CashTransaction.TX_EXPENSE_ACCRUED:
        if (
            contra_account is None
            or not contra_account.is_active
            or not contra_account.is_postable
            or not contra_account.code.startswith("61")
        ):
            raise ValidationError("حساب هزینهٔ فعال از گروه ۶۱ برای هزینهٔ پرداخت‌نشده الزامی است.")
        if party is not None and (not party.is_active or party.is_system):
            raise ValidationError("شخص انتخاب‌شده برای هزینهٔ پرداخت‌نشده باید فعال باشد.")

    elif tx_type == CashTransaction.TX_TRANSFER:
        if dest_fa is None or not dest_fa.is_active:
            raise ValidationError("برای انتقال وجه، حساب مالی مقصد باید فعال باشد.")
        if dest_fa.id == fa.id:
            raise ValidationError("حساب مبدأ و مقصد انتقال نمی‌توانند یکسان باشند.")

    elif tx_type == CashTransaction.TX_POS_SETTLEMENT:
        if fa.account_type != FinancialAccount.TYPE_BANK:
            raise ValidationError("تسویهٔ کارت‌خوان فقط برای حساب بانکی مجاز است.")

    elif tx_type in (
        CashTransaction.TX_OWNER_DRAW,
        CashTransaction.TX_OWNER_CONTRIBUTION,
    ):
        pass

    elif tx_type == CashTransaction.TX_CUSTOMER_REFUND:
        if party is None or not party.is_active:
            raise ValidationError("برای استرداد وجه، شخص فعال انتخاب کنید.")

    elif tx_type == CashTransaction.TX_VENDOR_REFUND:
        if party is None or not party.is_active or party.is_system:
            raise ValidationError("برای دریافت استرداد، شخص فعال انتخاب کنید.")

    elif tx_type == CashTransaction.TX_OTHER_INCOME:
        if (
            contra_account is None
            or not contra_account.is_active
            or not contra_account.is_postable
            or not contra_account.code.startswith("42")
        ):
            raise ValidationError("حساب سایر درآمدها (گروه ۴۲) برای درآمد متفرقه الزامی است.")

    elif tx_type == CashTransaction.TX_FREE_CASH_ENTRY:
        if free_direction not in (CashTransaction.FREE_IN, CashTransaction.FREE_OUT):
            raise ValidationError("جهت ورود یا خروج وجه را انتخاب کنید.")
        if (
            contra_account is None
            or not contra_account.is_active
            or not contra_account.is_postable
            or contra_account.code in CONTROL_ACCOUNT_CODES
            or contra_account.code in CLOSING_ONLY_ACCOUNT_CODES
            or contra_account.control_dimension_type != Account.DIM_NONE
        ):
            raise ValidationError("حساب مقابل سند آزاد باید معین فعال و غیرکنترلی باشد.")


def _compute_cashtx_payload_hash(
    *,
    business_id: int,
    tx_type: str,
    effective_date: datetime.date,
    amount_rial: int,
    fee_rial: int,
    free_direction: str,
    method: str,
    fa_id: int | None,
    dest_fa_id: int | None,
    party_id: int | None,
    contra_account_id: int | None,
    description: str,
) -> str:
    payload = {
        "business_id": business_id,
        "tx_type": tx_type,
        "effective_date": effective_date.isoformat(),
        "amount_rial": amount_rial,
        "fee_rial": fee_rial,
        "free_direction": free_direction,
        "method": method,
        "fa_id": fa_id,
        "dest_fa_id": dest_fa_id,
        "party_id": party_id,
        "contra_account_id": contra_account_id,
        "description": description.strip(),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def preflight_cash_transaction(
    *,
    business: Business,
    tx_type: str,
    effective_date: datetime.date,
    amount_rial: int,
    fee_rial: int = 0,
    method: str = CashTransaction.METHOD_CASH,
    free_direction: str = "",
    financial_account: FinancialAccount | int | None = None,
    destination_financial_account: FinancialAccount | int | None = None,
    party: Party | int | None = None,
    contra_account: Account | str | int | None = None,
) -> dict[str, Any]:
    """Read-only preflight check for treasury transactions (NEVER consumes idempotency_key)."""
    warnings: list[str] = []
    blocking_errors: list[str] = []

    fa = _resolve_fa(business, financial_account)
    dest_fa = _resolve_fa(business, destination_financial_account)
    party_obj = _resolve_party_obj(business, party)
    contra_acc = _resolve_account_obj(business, contra_account)
    if tx_type == CashTransaction.TX_OTHER_INCOME and contra_acc is None:
        contra_acc = _resolve_account_obj(business, "4201")

    if business.lock_date is not None and effective_date <= business.lock_date:
        blocking_errors.append("تاریخ تراکنش در بازه قفل‌شده قرار دارد.")

    fy = FiscalYear.objects.filter(
        business=business, start_date__lte=effective_date, end_date__gte=effective_date
    ).first()
    if fy is None or fy.status != FiscalYear.STATUS_OPEN:
        blocking_errors.append("سال مالی باز متناظر با تاریخ تراکنش یافت نشد.")

    try:
        _validate_cashtx_inputs(
            business=business,
            tx_type=tx_type,
            effective_date=effective_date,
            amount_rial=amount_rial,
            fee_rial=fee_rial,
            method=method,
            free_direction=free_direction,
            fa=fa,
            dest_fa=dest_fa,
            party=party_obj,
            contra_account=contra_acc,
        )
    except (TypeError, ValidationError) as exc:
        blocking_errors.append(exc.message if hasattr(exc, "message") else str(exc))
        return {
            "can_post": False,
            "requires_confirm": False,
            "warnings": warnings,
            "blocking_errors": blocking_errors,
        }

    # Check P-22 / P-23 refund caps
    if tx_type == CashTransaction.TX_CUSTOMER_REFUND and party_obj is not None:
        unused = get_party_unused_credit_1104(business, party_obj)
        if amount_rial > unused:
            blocking_errors.append(
                f"مبلغ استرداد به مشتری ({amount_rial}) از اعتبار مصرف‌نشده او ({unused}) بیشتر است."
            )
    elif tx_type == CashTransaction.TX_VENDOR_REFUND and party_obj is not None:
        unused = get_party_unused_debit_2101(business, party_obj)
        if amount_rial > unused:
            blocking_errors.append(
                f"مبلغ استرداد از تأمین‌کننده ({amount_rial}) از ماندهٔ بدهکار مصرف‌نشدهٔ او ({unused}) بیشتر است."
            )

    # Check negative cash balance for outbound transactions
    if tx_type == CashTransaction.TX_POS_SETTLEMENT and fa is not None:
        chk = check_cash_outflow_balance(
            financial_account=fa,
            bucket=CashMovement.BUCKET_IN_TRANSIT,
            effective_date=effective_date,
            outbound_amount=amount_rial,
        )
        if chk["would_go_negative"]:
            blocking_errors.append(
                f"موجودی وجوه در راه «{fa.name}» ({chk['min_eod_before']}) برای تسویه ({amount_rial}) کافی نیست."
            )
    elif fa is not None and _is_settled_outflow(tx_type, free_direction):
        out_amt = amount_rial + fee_rial
        chk = check_cash_outflow_balance(
            financial_account=fa,
            bucket=CashMovement.BUCKET_SETTLED,
            effective_date=effective_date,
            outbound_amount=out_amt,
        )
        if chk["would_go_negative"]:
            neg_date_fa = format_jalali(chk["first_negative_date"])
            msg = (
                f"مانده حساب «{fa.name}» در تاریخ {neg_date_fa} منفی می‌شود "
                f"(کمترین مانده: {chk['min_eod_before']}، مبلغ درخواستی: {out_amt})."
            )
            if fa.negative_balance_policy == FinancialAccount.NEG_BLOCK:
                blocking_errors.append(msg)
            else:
                warnings.append(msg)

    return {
        "can_post": len(blocking_errors) == 0,
        "requires_confirm": len(warnings) > 0,
        "warnings": warnings,
        "blocking_errors": blocking_errors,
    }


def _is_settled_outflow(tx_type: str, free_direction: str) -> bool:
    if tx_type in (
        CashTransaction.TX_PAYMENT,
        CashTransaction.TX_EXPENSE_CASH,
        CashTransaction.TX_TRANSFER,
        CashTransaction.TX_OWNER_DRAW,
        CashTransaction.TX_CUSTOMER_REFUND,
    ):
        return True
    if tx_type == CashTransaction.TX_FREE_CASH_ENTRY and free_direction == CashTransaction.FREE_OUT:
        return True
    return False


def post_cash_transaction(
    *,
    business: Business,
    tx_type: str,
    effective_date: datetime.date,
    amount_rial: int,
    actor: User,
    fee_rial: int = 0,
    method: str = CashTransaction.METHOD_CASH,
    free_direction: str = "",
    financial_account: FinancialAccount | int | None = None,
    destination_financial_account: FinancialAccount | int | None = None,
    party: Party | int | None = None,
    contra_account: Account | str | int | None = None,
    description: str = "",
    idempotency_key: str | None = None,
    confirm_warnings: bool = False,
    ip_address: str | None = None,
) -> CashTransaction:
    """Post a treasury CashTransaction atomically with account locking, CashMovement, and JournalEntry."""
    if tx_type == CashTransaction.TX_FREE_CASH_ENTRY:
        req_perm = PERM_MANUAL_JOURNAL
    elif tx_type in (
        CashTransaction.TX_OWNER_DRAW,
        CashTransaction.TX_OWNER_CONTRIBUTION,
    ):
        req_perm = PERM_OWNER_EQUITY
    else:
        req_perm = PERM_POST_DOCUMENT
    require_business_permission(
        actor,
        business,
        req_perm,
        resource_type="CashTransaction",
        ip_address=ip_address,
        action_label=f"post_cash_transaction:{tx_type}",
    )

    fa = _resolve_fa(business, financial_account)
    dest_fa = _resolve_fa(business, destination_financial_account)
    party_obj = _resolve_party_obj(business, party)
    contra_acc = _resolve_account_obj(business, contra_account)
    if tx_type == CashTransaction.TX_OTHER_INCOME and contra_acc is None:
        # Phase 3 (B-05): guided other-income entry defaults to 4201 «سایر درآمدها» (P-24).
        contra_acc = _resolve_account_obj(business, "4201")
    clean_idem = (idempotency_key or "").strip() or None

    try:
        # Batch 5-B: a member limited to some boxes / bank accounts can only pay or receive with them.
        check_financial_account_allowed(actor, business, fa)
        if dest_fa is not None:  # review 2026-12-13: the transfer destination too
            check_financial_account_allowed(actor, business, dest_fa)
        if business.lock_date is not None and effective_date <= business.lock_date:
            raise ValidationError("تاریخ تراکنش در بازه قفل‌شده قرار دارد.")

        fy = FiscalYear.objects.filter(
            business=business, start_date__lte=effective_date, end_date__gte=effective_date
        ).first()
        if fy is None or fy.status != FiscalYear.STATUS_OPEN:
            raise ValidationError("سال مالی باز متناظر با تاریخ تراکنش یافت نشد.")

        _validate_cashtx_inputs(
            business=business,
            tx_type=tx_type,
            effective_date=effective_date,
            amount_rial=amount_rial,
            fee_rial=fee_rial,
            method=method,
            free_direction=free_direction,
            fa=fa,
            dest_fa=dest_fa,
            party=party_obj,
            contra_account=contra_acc,
        )

        payload_hash = _compute_cashtx_payload_hash(
            business_id=business.id,
            tx_type=tx_type,
            effective_date=effective_date,
            amount_rial=amount_rial,
            fee_rial=fee_rial,
            free_direction=free_direction,
            method=method,
            fa_id=fa.id if fa else None,
            dest_fa_id=dest_fa.id if dest_fa else None,
            party_id=party_obj.id if party_obj else None,
            contra_account_id=contra_acc.id if contra_acc else None,
            description=description,
        )

        if clean_idem is not None:
            existing = CashTransaction.objects.filter(
                business=business, idempotency_key=clean_idem
            ).first()
            if existing is not None:
                if existing.payload_hash == payload_hash and existing.status in (
                    CashTransaction.STATUS_POSTED,
                    CashTransaction.STATUS_REVERSED,
                ):
                    return existing
                raise ValidationError("کلید یکتایی تکراری با محتوای متفاوت ارسال شده است.")

        fa_ids_to_lock = sorted(
            {obj.id for obj in (fa, dest_fa) if obj is not None}
        )

        negative_flag = False
        with transaction.atomic():
            slot, is_dup = acquire_idempotency_slot(business, clean_idem, payload_hash)
            if is_dup and slot is not None and slot.result_id is not None:
                return CashTransaction.objects.get(business=business, pk=slot.result_id)

            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=fy.id,
                financial_account_ids=fa_ids_to_lock,
                party_ids=[party_obj.id] if party_obj is not None else [],
            )

            # Fix-11: Re-check lock_date and FY status after acquiring locks
            locked_biz = Business.objects.get(pk=business.id)
            if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
                raise ValidationError("تاریخ تراکنش در بازه قفل‌شده قرار دارد.")
            locked_fy = FiscalYear.objects.get(pk=fy.id)
            if locked_fy.status != FiscalYear.STATUS_OPEN:
                raise ValidationError("سال مالی باز متناظر با تاریخ تراکنش یافت نشد.")

            locked_fas: dict[int, FinancialAccount] = {}
            if fa_ids_to_lock:
                for locked_fa in (
                    FinancialAccount.objects.filter(business=business, id__in=fa_ids_to_lock)
                    .order_by("id")
                ):
                    locked_fas[locked_fa.id] = locked_fa
            if fa is not None:
                fa = locked_fas[fa.id]
            if dest_fa is not None:
                dest_fa = locked_fas[dest_fa.id]

            # Strict refund caps under lock
            if tx_type == CashTransaction.TX_CUSTOMER_REFUND:
                unused = get_party_unused_credit_1104(business, party_obj)
                if amount_rial > unused:
                    raise ValidationError(
                        f"مبلغ استرداد به مشتری ({amount_rial}) از اعتبار مصرف‌نشده ({unused}) بیشتر است."
                    )
            elif tx_type == CashTransaction.TX_VENDOR_REFUND:
                unused = get_party_unused_debit_2101(business, party_obj)
                if amount_rial > unused:
                    raise ValidationError(
                        f"مبلغ استرداد از تأمین‌کننده ({amount_rial}) از ماندهٔ بدهکار مصرف‌نشده ({unused}) بیشتر است."
                    )

            # Negative cash balance guard (after row lock)
            if tx_type == CashTransaction.TX_POS_SETTLEMENT:
                chk = check_cash_outflow_balance(
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_IN_TRANSIT,
                    effective_date=effective_date,
                    outbound_amount=amount_rial,
                )
                if chk["would_go_negative"]:
                    raise ValidationError(
                        f"موجودی وجوه در راه «{fa.name}» ({chk['min_eod_before']}) برای تسویه ({amount_rial}) کافی نیست."
                    )
            elif fa is not None and _is_settled_outflow(tx_type, free_direction):
                out_amt = amount_rial + fee_rial
                chk = check_cash_outflow_balance(
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    outbound_amount=out_amt,
                )
                if chk["would_go_negative"]:
                    neg_date_fa = format_jalali(chk["first_negative_date"])
                    msg = (
                        f"مانده حساب «{fa.name}» در تاریخ {neg_date_fa} منفی می‌شود "
                        f"(حداقل مانده موجود: {chk['min_eod_before']}، مبلغ خروجی: {out_amt})."
                    )
                    if fa.negative_balance_policy == FinancialAccount.NEG_BLOCK:
                        raise ValidationError(msg)
                    if not confirm_warnings:
                        raise ValidationError(
                            f"{msg} تایید کاربر برای ثبت با مانده منفی الزامی است."
                        )
                    negative_flag = True

            mark_party_role(
                party_obj,
                customer=tx_type in (CashTransaction.TX_RECEIPT, CashTransaction.TX_CUSTOMER_REFUND),
                vendor=tx_type
                in (
                    CashTransaction.TX_PAYMENT,
                    CashTransaction.TX_VENDOR_REFUND,
                    CashTransaction.TX_EXPENSE_ACCRUED,
                ),
            )
            tx = CashTransaction.objects.create(
                business=business,
                fiscal_year=fy,
                tx_type=tx_type,
                status=CashTransaction.STATUS_DRAFT,
                number=None,
                effective_date=effective_date,
                amount_rial=amount_rial,
                fee_rial=fee_rial,
                free_direction=free_direction,
                method=method,
                financial_account=fa,
                destination_financial_account=dest_fa,
                party=party_obj,
                contra_account=contra_acc,
                description=(description or "").strip(),
                negative_balance_warning_acknowledged=negative_flag,
                idempotency_key=clean_idem,
                payload_hash=payload_hash,
                created_by=actor,
            )

            journal_lines: list[JournalLineInput] = []
            mv_method = method if method in (
                CashMovement.METHOD_CASH,
                CashMovement.METHOD_POS,
                CashMovement.METHOD_BANK_TRANSFER,
                CashMovement.METHOD_OTHER,
            ) else CashMovement.METHOD_OTHER

            if tx_type == CashTransaction.TX_RECEIPT:
                gl_code, dim_type, bucket = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=bucket,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_IN,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                journal_lines.extend(
                    [
                        JournalLineInput(
                            account=gl_code,
                            debit=amount_rial,
                            description=f"دریافت از {party_obj.name}",
                            dimension_type=dim_type,
                            dimension_id=fa.id,
                            rule_code="P-08",
                        ),
                        JournalLineInput(
                            account="1104",
                            credit=amount_rial,
                            description=f"دریافت از {party_obj.name}",
                            dimension_type=Account.DIM_PARTY,
                            dimension_id=party_obj.id,
                            rule_code="P-08",
                        ),
                    ]
                )
                rule_code = "P-08"

            elif tx_type == CashTransaction.TX_PAYMENT:
                gl_code, dim_type, bucket = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=bucket,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_OUT,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                journal_lines.extend(
                    [
                        JournalLineInput(
                            account="2101",
                            debit=amount_rial,
                            description=f"پرداخت به {party_obj.name}",
                            dimension_type=Account.DIM_PARTY,
                            dimension_id=party_obj.id,
                            rule_code="P-09",
                        ),
                        JournalLineInput(
                            account=gl_code,
                            credit=amount_rial,
                            description=f"پرداخت به {party_obj.name}",
                            dimension_type=dim_type,
                            dimension_id=fa.id,
                            rule_code="P-09",
                        ),
                    ]
                )
                rule_code = "P-09"

            elif tx_type == CashTransaction.TX_EXPENSE_CASH:
                gl_code, dim_type, bucket = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=bucket,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_OUT,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                journal_lines.extend(
                    [
                        JournalLineInput(
                            account=contra_acc,
                            debit=amount_rial,
                            description=tx.description or contra_acc.name,
                            rule_code="P-10",
                        ),
                        JournalLineInput(
                            account=gl_code,
                            credit=amount_rial,
                            description=tx.description or contra_acc.name,
                            dimension_type=dim_type,
                            dimension_id=fa.id,
                            rule_code="P-10",
                        ),
                    ]
                )
                rule_code = "P-10"

            elif tx_type == CashTransaction.TX_EXPENSE_ACCRUED:
                journal_lines.append(
                    JournalLineInput(
                        account=contra_acc,
                        debit=amount_rial,
                        description=tx.description or contra_acc.name,
                        rule_code="P-11",
                    )
                )
                if party_obj is not None:
                    journal_lines.append(
                        JournalLineInput(
                            account="2101",
                            credit=amount_rial,
                            description=tx.description or party_obj.name,
                            dimension_type=Account.DIM_PARTY,
                            dimension_id=party_obj.id,
                            rule_code="P-11",
                        )
                    )
                else:
                    journal_lines.append(
                        JournalLineInput(
                            account="2103",
                            credit=amount_rial,
                            description=tx.description or "هزینه پرداخت‌نشده",
                            rule_code="P-11",
                        )
                    )
                rule_code = "P-11"

            elif tx_type == CashTransaction.TX_TRANSFER:
                src_code, src_dim, _ = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                dst_code, dst_dim, _ = _cash_gl_routing(
                    business, dest_fa, tx_type=tx_type, method=method
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_OUT,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=dest_fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_IN,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=2,
                )
                journal_lines.extend(
                    [
                        JournalLineInput(
                            account=dst_code,
                            debit=amount_rial,
                            description=f"انتقال از {fa.name}",
                            dimension_type=dst_dim,
                            dimension_id=dest_fa.id,
                            rule_code="P-12",
                        ),
                        JournalLineInput(
                            account=src_code,
                            credit=amount_rial,
                            description=f"انتقال به {dest_fa.name}",
                            dimension_type=src_dim,
                            dimension_id=fa.id,
                            rule_code="P-12",
                        ),
                    ]
                )
                if fee_rial > 0:
                    CashMovement.objects.create(
                        business=business,
                        financial_account=fa,
                        bucket=CashMovement.BUCKET_SETTLED,
                        effective_date=effective_date,
                        direction=CashMovement.DIR_OUT,
                        amount_rial=fee_rial,
                        method=mv_method,
                        source_type="cash_tx",
                        source_id=tx.id,
                        source_line_id=3,
                    )
                    journal_lines.extend(
                        [
                            JournalLineInput(
                                account="6106",
                                debit=fee_rial,
                                description="کارمزد انتقال وجه",
                                rule_code="P-12",
                            ),
                            JournalLineInput(
                                account=src_code,
                                credit=fee_rial,
                                description="کارمزد انتقال وجه",
                                dimension_type=src_dim,
                                dimension_id=fa.id,
                                rule_code="P-12",
                            ),
                        ]
                    )
                rule_code = "P-12"

            elif tx_type == CashTransaction.TX_POS_SETTLEMENT:
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_IN_TRANSIT,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_OUT,
                    amount_rial=amount_rial,
                    method=CashMovement.METHOD_POS,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_IN,
                    amount_rial=amount_rial,
                    method=CashMovement.METHOD_POS,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=2,
                )
                journal_lines.extend(
                    [
                        JournalLineInput(
                            account="1102",
                            debit=amount_rial,
                            description=f"واریز کارت‌خوان به {fa.name}",
                            dimension_type=Account.DIM_BANK_ACCOUNT,
                            dimension_id=fa.id,
                            rule_code="P-13",
                        ),
                        JournalLineInput(
                            account="1103",
                            credit=amount_rial,
                            description=f"تسویه وجوه در راه {fa.name}",
                            dimension_type=Account.DIM_BANK_ACCOUNT,
                            dimension_id=fa.id,
                            rule_code="P-13",
                        ),
                    ]
                )
                rule_code = "P-13"

            elif tx_type in (
                CashTransaction.TX_OWNER_DRAW,
                CashTransaction.TX_OWNER_CONTRIBUTION,
            ):
                gl_code, dim_type, _ = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                is_draw = tx_type == CashTransaction.TX_OWNER_DRAW
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_OUT if is_draw else CashMovement.DIR_IN,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                if is_draw:
                    journal_lines.extend(
                        [
                            JournalLineInput(account="3102", debit=amount_rial, description="برداشت مالک", rule_code="P-14"),
                            JournalLineInput(
                                account=gl_code,
                                credit=amount_rial,
                                description="برداشت مالک",
                                dimension_type=dim_type,
                                dimension_id=fa.id,
                                rule_code="P-14",
                            ),
                        ]
                    )
                else:
                    journal_lines.extend(
                        [
                            JournalLineInput(
                                account=gl_code,
                                debit=amount_rial,
                                description="آورده مالک",
                                dimension_type=dim_type,
                                dimension_id=fa.id,
                                rule_code="P-14",
                            ),
                            JournalLineInput(account="3102", credit=amount_rial, description="آورده مالک", rule_code="P-14"),
                        ]
                    )
                rule_code = "P-14"

            elif tx_type == CashTransaction.TX_CUSTOMER_REFUND:
                gl_code, dim_type, _ = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_OUT,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                journal_lines.extend(
                    [
                        JournalLineInput(
                            account="1104",
                            debit=amount_rial,
                            description=f"استرداد وجه به {party_obj.name}",
                            dimension_type=Account.DIM_PARTY,
                            dimension_id=party_obj.id,
                            rule_code="P-22",
                        ),
                        JournalLineInput(
                            account=gl_code,
                            credit=amount_rial,
                            description=f"استرداد وجه به {party_obj.name}",
                            dimension_type=dim_type,
                            dimension_id=fa.id,
                            rule_code="P-22",
                        ),
                    ]
                )
                rule_code = "P-22"

            elif tx_type == CashTransaction.TX_VENDOR_REFUND:
                gl_code, dim_type, _ = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_IN,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                journal_lines.extend(
                    [
                        JournalLineInput(
                            account=gl_code,
                            debit=amount_rial,
                            description=f"دریافت استرداد از {party_obj.name}",
                            dimension_type=dim_type,
                            dimension_id=fa.id,
                            rule_code="P-23",
                        ),
                        JournalLineInput(
                            account="2101",
                            credit=amount_rial,
                            description=f"دریافت استرداد از {party_obj.name}",
                            dimension_type=Account.DIM_PARTY,
                            dimension_id=party_obj.id,
                            rule_code="P-23",
                        ),
                    ]
                )
                rule_code = "P-23"

            elif tx_type == CashTransaction.TX_OTHER_INCOME:
                # Phase 3 (B-05): other income is the guided P-24 inflow
                # (spec example: bank interest to 4201), usable in simple mode.
                gl_code, dim_type, _ = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_IN,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                journal_lines.extend(
                    [
                        JournalLineInput(
                            account=gl_code,
                            debit=amount_rial,
                            description=tx.description or contra_acc.name,
                            dimension_type=dim_type,
                            dimension_id=fa.id,
                            rule_code="P-24",
                        ),
                        JournalLineInput(
                            account=contra_acc,
                            credit=amount_rial,
                            description=tx.description or contra_acc.name,
                            rule_code="P-24",
                        ),
                    ]
                )
                rule_code = "P-24"

            else:
                # P-24 Free Cash Entry
                gl_code, dim_type, _ = _cash_gl_routing(
                    business, fa, tx_type=tx_type, method=method
                )
                is_in = free_direction == CashTransaction.FREE_IN
                CashMovement.objects.create(
                    business=business,
                    financial_account=fa,
                    bucket=CashMovement.BUCKET_SETTLED,
                    effective_date=effective_date,
                    direction=CashMovement.DIR_IN if is_in else CashMovement.DIR_OUT,
                    amount_rial=amount_rial,
                    method=mv_method,
                    source_type="cash_tx",
                    source_id=tx.id,
                    source_line_id=1,
                )
                if is_in:
                    journal_lines.extend(
                        [
                            JournalLineInput(
                                account=gl_code,
                                debit=amount_rial,
                                description=tx.description or contra_acc.name,
                                dimension_type=dim_type,
                                dimension_id=fa.id,
                                rule_code="P-24",
                            ),
                            JournalLineInput(
                                account=contra_acc,
                                credit=amount_rial,
                                description=tx.description or contra_acc.name,
                                rule_code="P-24",
                            ),
                        ]
                    )
                else:
                    journal_lines.extend(
                        [
                            JournalLineInput(
                                account=contra_acc,
                                debit=amount_rial,
                                description=tx.description or contra_acc.name,
                                rule_code="P-24",
                            ),
                            JournalLineInput(
                                account=gl_code,
                                credit=amount_rial,
                                description=tx.description or contra_acc.name,
                                dimension_type=dim_type,
                                dimension_id=fa.id,
                                rule_code="P-24",
                            ),
                        ]
                    )
                rule_code = "P-24"

            tx_num = DocumentCounter.next_number(business.id, f"cash_tx_{tx_type}", fy.id)
            je = post_journal_entry(
                business=business,
                effective_date=effective_date,
                description=tx.description or f"{tx.get_tx_type_display()} شماره {tx_num}",
                lines=journal_lines,
                actor=actor,
                fiscal_year=fy,
                source_type=f"cash_tx_{tx_type}",
                source_id=tx.id,
                entry_role=JournalEntry.ROLE_PRIMARY,
                rule_code=rule_code,
                is_manual=False,
                ip_address=ip_address,
            )

            tx.number = tx_num
            tx.journal_entry = je
            tx.status = CashTransaction.STATUS_POSTED
            tx.posted_by = actor
            tx.posted_at = timezone.now()
            tx.save(
                update_fields=["number", "journal_entry", "status", "posted_by", "posted_at"]
            )
            if tx_type in (
                CashTransaction.TX_CUSTOMER_REFUND,
                CashTransaction.TX_VENDOR_REFUND,
            ):
                side = (
                    "customer"
                    if tx_type == CashTransaction.TX_CUSTOMER_REFUND
                    else "vendor"
                )
                rem_refund = amount_rial
                for src in list_party_credit_sources(business, party_obj, side):
                    if rem_refund <= 0:
                        break
                    take = min(rem_refund, src["remaining_capacity"])
                    if take > 0:
                        Allocation.objects.create(
                            business=business,
                            source_type=src["source_type"],
                            source_id=src["source_id"],
                            target_type=Allocation.TARGET_REFUND,
                            target_id=tx.id,
                            amount_rial=take,
                            status=Allocation.STATUS_ACTIVE,
                            created_by=actor,
                        )
                        rem_refund -= take
                if rem_refund != 0:
                    raise ValidationError("ظرفیت منابع اعتبار برای پوشش کامل استرداد کافی نیست.")
            verify_source_parity(business, "cash_tx", tx.id)
            complete_idempotency_slot(slot, "cash_tx", tx.id)

            record_audit_event(
                event_type="cash_tx_posted",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="CashTransaction",
                resource_id=str(tx.pk),
                flags=["negative_cash"] if negative_flag else [],
                details={
                    "tx_type": tx.tx_type,
                    "number": tx.number,
                    "amount_rial": tx.amount_rial,
                    "journal_number": je.number,
                },
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="cash_tx_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="CashTransaction",
            details={"tx_type": tx_type, "error": str(exc)},
            ip_address=ip_address,
        )
        raise

    return tx


def _cash_sale_line_key(ln: Any) -> list[Any]:
    """Stable, hashable view of one cash-sale line (InvoiceLineInput or dict)."""
    get = (lambda k: getattr(ln, k, None)) if isinstance(ln, InvoiceLineInput) else (lambda k: ln.get(k))
    def _ref(v: Any) -> Any:
        return getattr(v, "pk", v)
    return [
        _ref(get("item")), _ref(get("expense_account")), get("qty_milli") or 0,
        get("unit_price_rial") or 0, get("line_discount_rial") or 0,
        get("unit_name") or "", _ref(get("reference_line")), get("description") or "",
    ]


def post_cash_sale_invoice(
    *,
    business: Business,
    effective_date: datetime.date,
    party: Party | int,
    lines: Iterable[InvoiceLineInput | dict],
    financial_account: FinancialAccount | int,
    actor: User,
    method: str = CashTransaction.METHOD_CASH,
    invoice_discount_rial: int = 0,
    description: str = "",
    idempotency_key: str | None = None,
    confirm_warnings: bool = False,
    ip_address: str | None = None,
    shipping: dict | None = None,
    warehouse: Warehouse | None = None,
) -> tuple[Invoice, CashTransaction, Allocation]:
    """P-03: In a single atomic transaction, post sales Invoice + P-08 Receipt + full Allocation."""
    fa = _resolve_fa(business, financial_account)
    if fa is None or not fa.is_active:
        raise ValidationError("صندوق یا حساب بانکی فعال برای فروش نقدی الزامی است.")

    party_id = party.id if isinstance(party, Party) else party
    wh = warehouse or ensure_default_warehouse(business)  # batch 5-C3: the chosen warehouse
    fy = FiscalYear.objects.filter(
        business=business, start_date__lte=effective_date, end_date__gte=effective_date
    ).first()

    # Collect goods item IDs up-front so acquire_posting_locks locks StockBalance -> FinancialAccount -> Party
    line_list = list(lines)
    stock_items: list[tuple[int, int]] = []
    for raw_ln in line_list:
        it_ref = raw_ln.item if isinstance(raw_ln, InvoiceLineInput) else raw_ln.get("item")
        if isinstance(it_ref, Item) and it_ref.item_type == Item.TYPE_GOODS:
            stock_items.append((it_ref.id, wh.id))
        elif isinstance(it_ref, int):
            it_obj = Item.objects.filter(business=business, pk=it_ref, item_type=Item.TYPE_GOODS).first()
            if it_obj is not None:
                stock_items.append((it_obj.id, wh.id))

    clean_idem = (idempotency_key or "").strip() or None
    cs_hash = hashlib.sha256(
        json.dumps(
            {
                "business_id": business.id,
                "effective_date": effective_date.isoformat(),
                "party_id": party_id,
                "fa_id": fa.id,
                "method": method,
                "invoice_discount_rial": invoice_discount_rial,
                # Review 2026-12-13: the full content, not just the row count,
                # so the same key with different goods/prices is rejected
                # (T-11) instead of silently returning the earlier invoice.
                "lines": [_cash_sale_line_key(ln) for ln in line_list],
                "warehouse_id": wh.id,
                "description": description or "",
                "shipping": shipping or {},
            },
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()

    with transaction.atomic():
        slot, is_dup = acquire_idempotency_slot(business, clean_idem, cs_hash)
        if is_dup and slot is not None and slot.result_id is not None:
            inv = Invoice.objects.get(business=business, pk=slot.result_id)
            alloc = Allocation.objects.get(
                business=business,
                target_type=Allocation.TARGET_INVOICE,
                target_id=inv.id,
                status=Allocation.STATUS_ACTIVE,
            )
            receipt = CashTransaction.objects.get(business=business, pk=alloc.source_id)
            return inv, receipt, alloc

        acquire_posting_locks(
            business_id=business.id,
            fiscal_year_id=fy.id if fy is not None else None,
            stock_items=stock_items,
            financial_account_ids=[fa.id],
            party_ids=[party_id] if isinstance(party_id, int) else [],
        )

        inv = post_invoice(
            business=business,
            invoice_type=Invoice.TYPE_SALES,
            effective_date=effective_date,
            party=party,
            lines=line_list,
            warehouse=wh,
            invoice_discount_rial=invoice_discount_rial,
            description=description,
            shipping=shipping,
            idempotency_key=None,
            confirm_warnings=confirm_warnings,
            actor=actor,
            ip_address=ip_address,
        )
        if inv.net_total_rial <= 0:
            # Review 2026-12-13: a zero receipt cannot exist; say why instead
            # of failing deep inside the receipt.
            raise ValidationError(
                "مبلغ این فاکتور صفر است و دریافتی ندارد؛ آن را به‌صورت «نسیه» ثبت کنید."
            )
        receipt = post_cash_transaction(
            business=business,
            tx_type=CashTransaction.TX_RECEIPT,
            effective_date=effective_date,
            amount_rial=inv.net_total_rial,
            method=method,
            financial_account=fa,
            party=inv.party,
            description=f"دریافت نقدی بابت فاکتور فروش {inv.number}",
            idempotency_key=None,
            actor=actor,
            ip_address=ip_address,
        )
        alloc = allocate_amount(
            business=business,
            source_type=Allocation.SOURCE_CASH_TX,
            source_id=receipt.id,
            target_type=Allocation.TARGET_INVOICE,
            target_id=inv.id,
            amount_rial=inv.net_total_rial,
            actor=actor,
            ip_address=ip_address,
        )
        complete_idempotency_slot(slot, "cash_sale", inv.id)
    return inv, receipt, alloc


def reverse_cash_transaction(
    *,
    tx: CashTransaction,
    effective_date: datetime.date,
    reason: str,
    actor: User,
    confirm_warnings: bool = False,
    ip_address: str | None = None,
) -> CashTransaction:
    """Reverse a posted CashTransaction: release allocations, guard negative cash, reverse JE & CashMovements."""
    business = tx.business
    require_business_permission(
        actor,
        business,
        PERM_REVERSE_DOCUMENT,
        resource_type="CashTransaction",
        resource_id=str(tx.pk),
        ip_address=ip_address,
        action_label="reverse_cash_transaction",
    )

    clean_reason = (reason or "").strip()
    try:
        if not clean_reason:
            raise ValidationError("ذکر دلیل معکوس‌کردن الزامی است.")
        if tx.status != CashTransaction.STATUS_POSTED:
            raise ValidationError("فقط تراکنش قطعی قابل معکوس‌کردن است.")
        if effective_date < tx.effective_date:
            raise ValidationError("تاریخ معکوس نمی‌تواند پیش از تاریخ تراکنش باشد.")
        if business.lock_date is not None and effective_date <= business.lock_date:
            raise ValidationError("تاریخ معکوس در بازه قفل‌شده قرار دارد.")

        fa_ids = sorted(
            {
                fid
                for fid in (tx.financial_account_id, tx.destination_financial_account_id)
                if fid is not None
            }
        )
        # Unlocked pre-read of related allocations to collect parties & allocation IDs for canonical lock planner
        pre_alloc_rows = list(
            Allocation.objects.filter(
                business=business,
                status=Allocation.STATUS_ACTIVE,
                source_type=Allocation.SOURCE_CASH_TX,
                source_id=tx.id,
            ).values("id", "target_type", "target_id")
        ) + list(
            Allocation.objects.filter(
                business=business,
                status=Allocation.STATUS_ACTIVE,
                target_type__in=(Allocation.TARGET_REFUND, Allocation.TARGET_ACCRUED_EXPENSE),
                target_id=tx.id,
            ).values("id", "source_type", "source_id")
        )
        pre_alloc_ids = [r["id"] for r in pre_alloc_rows]
        pre_party_ids = {tx.party_id} if tx.party_id is not None else set()
        for r in pre_alloc_rows:
            if r.get("source_type") == Allocation.SOURCE_CASH_TX:
                pid = CashTransaction.objects.filter(pk=r["source_id"]).values_list("party_id", flat=True).first()
                if pid:
                    pre_party_ids.add(pid)
            elif r.get("source_type") == Allocation.SOURCE_RETURN_CREDIT:
                pid = Invoice.objects.filter(pk=r["source_id"]).values_list("party_id", flat=True).first()
                if pid:
                    pre_party_ids.add(pid)

        with transaction.atomic():
            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=tx.fiscal_year_id,
                financial_account_ids=fa_ids,
                party_ids=sorted(pre_party_ids),
                cash_tx_ids=[tx.id],
                allocation_ids=pre_alloc_ids,
            )
            locked_biz = Business.objects.get(pk=business.id)
            locked_fas: dict[int, FinancialAccount] = {}
            if fa_ids:
                for lfa in (
                    FinancialAccount.objects.filter(business=business, id__in=fa_ids)
                    .order_by("id")
                ):
                    locked_fas[lfa.id] = lfa

            locked_tx = CashTransaction.objects.get(pk=tx.pk)
            if locked_tx.status != CashTransaction.STATUS_POSTED:
                raise ValidationError("این تراکنش پیش‌تر معکوس شده است.")
            if effective_date < locked_tx.effective_date:
                raise ValidationError("تاریخ معکوس نمی‌تواند پیش از تاریخ تراکنش باشد.")
            if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
                raise ValidationError("تاریخ معکوس در بازه قفل‌شده قرار دارد.")

            # Fix-10b: Block reversing a receipt/payment that has active allocations to a Refund (P-22/P-23)
            if Allocation.objects.filter(
                business=business,
                source_type=Allocation.SOURCE_CASH_TX,
                source_id=locked_tx.id,
                target_type=Allocation.TARGET_REFUND,
                status=Allocation.STATUS_ACTIVE,
            ).exists():
                raise ValidationError("این تراکنش دارای استرداد فعال است؛ ابتدا سند استرداد را معکوس کنید.")

            # Release any active allocations linked as source or target
            now = timezone.now()
            for alloc in Allocation.objects.filter(
                business=business,
                source_type=Allocation.SOURCE_CASH_TX,
                source_id=locked_tx.id,
                status=Allocation.STATUS_ACTIVE,
            ):
                alloc.status = Allocation.STATUS_RELEASED
                alloc.released_at = now
                alloc.release_reason = f"معکوس سند خزانه: {clean_reason}"
                alloc.save(update_fields=["status", "released_at", "release_reason"])

            for alloc in Allocation.objects.filter(
                business=business,
                target_type__in=(Allocation.TARGET_REFUND, Allocation.TARGET_ACCRUED_EXPENSE),
                target_id=locked_tx.id,
                status=Allocation.STATUS_ACTIVE,
            ):
                alloc.status = Allocation.STATUS_RELEASED
                alloc.released_at = now
                alloc.release_reason = f"معکوس سند استرداد/هزینه معوق: {clean_reason}"
                alloc.save(update_fields=["status", "released_at", "release_reason"])

            orig_movements = list(
                CashMovement.objects.filter(
                    business=business, source_type="cash_tx", source_id=locked_tx.id
                ).order_by("id")
            )

            negative_flag = False
            for mv in orig_movements:
                fa_locked = locked_fas[mv.financial_account_id]
                opp_dir = (
                    CashMovement.DIR_OUT
                    if mv.direction == CashMovement.DIR_IN
                    else CashMovement.DIR_IN
                )
                if opp_dir == CashMovement.DIR_OUT:
                    chk = check_cash_outflow_balance(
                        financial_account=fa_locked,
                        bucket=mv.bucket,
                        effective_date=effective_date,
                        outbound_amount=mv.amount_rial,
                    )
                    if chk["would_go_negative"]:
                        if (
                            mv.bucket == CashMovement.BUCKET_IN_TRANSIT
                            or fa_locked.negative_balance_policy == FinancialAccount.NEG_BLOCK
                        ):
                            raise ValidationError(
                                f"معکوس این تراکنش مانده حساب «{fa_locked.name}» را منفی می‌کند و در حالت block مجاز نیست."
                            )
                        if not confirm_warnings:
                            raise ValidationError(
                                f"معکوس این تراکنش مانده «{fa_locked.name}» را منفی می‌کند؛ تایید کاربر الزامی است."
                            )
                        negative_flag = True

                CashMovement.objects.create(
                    business=business,
                    financial_account=fa_locked,
                    bucket=mv.bucket,
                    effective_date=effective_date,
                    direction=opp_dir,
                    amount_rial=mv.amount_rial,
                    method=mv.method,
                    source_type="cash_tx_reversal",
                    source_id=locked_tx.id,
                    source_line_id=mv.id,
                )

            reverse_journal_entry(
                entry=locked_tx.journal_entry,
                effective_date=effective_date,
                reason=clean_reason,
                actor=actor,
                ip_address=ip_address,
                _domain_call=True,
            )

            locked_tx.status = CashTransaction.STATUS_REVERSED
            locked_tx.reversal_date = effective_date
            locked_tx.save(update_fields=["status", "reversal_date"])
            verify_source_parity(business, "cash_tx", locked_tx.id)

            record_audit_event(
                event_type="cash_tx_reversed",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="CashTransaction",
                resource_id=str(locked_tx.pk),
                flags=["negative_cash"] if negative_flag else [],
                details={"reason": clean_reason, "number": locked_tx.number},
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="cash_tx_reverse_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="CashTransaction",
            resource_id=str(tx.pk),
            details={"error": str(exc)},
            ip_address=ip_address,
        )
        raise

    tx.refresh_from_db()
    return tx


def post_party_adjustment(
    *,
    business: Business,
    effective_date: datetime.date,
    party: Party | int,
    direction: str,
    contra_account: Account | str | int,
    amount_rial: int,
    actor: User,
    account_code: str | None = None,
    description: str = "",
    idempotency_key: str | None = None,
    ip_address: str | None = None,
) -> PartyAdjustment:
    """Fix-09 (P-25): Post a PartyAdjustment (increase/decrease 1104 or 2101 against a non-control account)."""
    require_business_permission(
        actor,
        business,
        PERM_MANUAL_JOURNAL,
        resource_type="PartyAdjustment",
        ip_address=ip_address,
        action_label="post_party_adjustment",
    )

    try:
        if isinstance(amount_rial, (float, bool)) or not isinstance(amount_rial, int):
            raise TypeError("amount_rial must be integer Rials")
        if amount_rial <= 0:
            raise ValidationError("مبلغ تعدیل باید بزرگ‌تر از صفر باشد.")
        if direction not in (PartyAdjustment.DIR_INCREASE, PartyAdjustment.DIR_DECREASE):
            raise ValidationError("جهت تعدیل نامعتبر است.")

        if isinstance(party, Party):
            party_obj = party if party.business_id == business.id else None
        else:
            party_obj = Party.objects.filter(business=business, pk=party).first()
        if party_obj is None or not party_obj.is_active:
            raise ValidationError("شخص فعال یافت نشد.")

        if account_code is None:
            acc_code = (
                PartyAdjustment.ACCOUNT_AP
                if party_obj.is_vendor and not party_obj.is_customer
                else PartyAdjustment.ACCOUNT_AR
            )
        else:
            acc_code = account_code
        if acc_code == PartyAdjustment.ACCOUNT_AP and party_obj.is_system:
            raise ValidationError("برای «مشتری متفرقه» فقط حساب ۱۱۰۴ مجاز است.")
        if acc_code not in (PartyAdjustment.ACCOUNT_AR, PartyAdjustment.ACCOUNT_AP):
            raise ValidationError("حساب کنترلی شخص باید ۱۱۰۴ یا ۲۱۰۱ باشد.")

        if isinstance(contra_account, Account):
            contra = contra_account if contra_account.business_id == business.id else None
        elif isinstance(contra_account, int) and not isinstance(contra_account, bool):
            contra = Account.objects.filter(business=business, pk=contra_account).first()
        elif isinstance(contra_account, str):
            c_code = normalize_digits(contra_account)
            contra = Account.objects.filter(business=business, code=c_code).first() if c_code else None
        else:
            contra = None
        if contra is None or not contra.is_active or not contra.is_postable:
            raise ValidationError("حساب مقابل فعال و قابل ثبت یافت نشد.")
        if contra.code in CONTROL_ACCOUNT_CODES or contra.code == "3104":
            raise ValidationError("حساب مقابل سند تعدیل نمی‌تواند حساب کنترلی یا ۳۱٠۴ باشد.")
        if contra.control_dimension_type != Account.DIM_NONE:
            # e.g. 1109/2106 (cheques, person detail): they would lose their detail.
            raise ValidationError("حساب مقابل سند تعدیل نمی‌تواند حسابی باشد که تفصیلی دارد (مثل اسناد دریافتنی یا پرداختنی).")

        if business.lock_date is not None and effective_date <= business.lock_date:
            raise ValidationError("تاریخ سند تعدیل در بازه قفل‌شده قرار دارد.")
        fy = FiscalYear.objects.filter(
            business=business, start_date__lte=effective_date, end_date__gte=effective_date
        ).first()
        if fy is None or fy.status != FiscalYear.STATUS_OPEN:
            raise ValidationError("سال مالی باز متناظر با تاریخ سند یافت نشد.")

        clean_idem = (idempotency_key or "").strip() or None
        payload_hash = hashlib.sha256(
            json.dumps(
                {
                    "business_id": business.id,
                    "party_id": party_obj.id,
                    "account_code": acc_code,
                    "direction": direction,
                    "contra_id": contra.id,
                    "amount_rial": amount_rial,
                    "effective_date": effective_date.isoformat(),
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        with transaction.atomic():
            slot, is_dup = acquire_idempotency_slot(business, clean_idem, payload_hash)
            if is_dup and slot is not None and slot.result_id is not None:
                return PartyAdjustment.objects.get(business=business, pk=slot.result_id)

            acquire_posting_locks(
                business_id=business.id,
                fiscal_year_id=fy.id,
                party_ids=[party_obj.id],
            )
            locked_biz = Business.objects.get(pk=business.id)
            if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
                raise ValidationError("تاریخ سند تعدیل در بازه قفل‌شده قرار دارد.")
            locked_fy = FiscalYear.objects.get(pk=fy.id)
            if locked_fy.status != FiscalYear.STATUS_OPEN:
                raise ValidationError("سال مالی باز متناظر با تاریخ سند یافت نشد.")

            mark_party_role(
                party_obj,
                customer=acc_code == PartyAdjustment.ACCOUNT_AR,
                vendor=acc_code == PartyAdjustment.ACCOUNT_AP,
            )
            adj = PartyAdjustment.objects.create(
                business=business,
                fiscal_year=fy,
                party=party_obj,
                account_code=acc_code,
                direction=direction,
                contra_account=contra,
                amount_rial=amount_rial,
                effective_date=effective_date,
                status=PartyAdjustment.STATUS_DRAFT,
                description=(description or "").strip(),
                idempotency_key=clean_idem,
                payload_hash=payload_hash,
                created_by=actor,
            )

            # Customer (1104): increase = Dr 1104 / Cr contra; decrease = Dr contra / Cr 1104
            # Vendor (2101): increase = Dr contra / Cr 2101; decrease = Dr 2101 / Cr contra
            party_is_debit = (
                (acc_code == PartyAdjustment.ACCOUNT_AR and direction == PartyAdjustment.DIR_INCREASE)
                or (acc_code == PartyAdjustment.ACCOUNT_AP and direction == PartyAdjustment.DIR_DECREASE)
            )
            desc_text = adj.description or f"تعدیل حساب {party_obj.name}"
            if party_is_debit:
                j_lines = [
                    JournalLineInput(
                        account=acc_code,
                        debit=amount_rial,
                        description=desc_text,
                        dimension_type=Account.DIM_PARTY,
                        dimension_id=party_obj.id,
                        rule_code="P-25",
                    ),
                    JournalLineInput(
                        account=contra,
                        credit=amount_rial,
                        description=desc_text,
                        rule_code="P-25",
                    ),
                ]
            else:
                j_lines = [
                    JournalLineInput(
                        account=contra,
                        debit=amount_rial,
                        description=desc_text,
                        rule_code="P-25",
                    ),
                    JournalLineInput(
                        account=acc_code,
                        credit=amount_rial,
                        description=desc_text,
                        dimension_type=Account.DIM_PARTY,
                        dimension_id=party_obj.id,
                        rule_code="P-25",
                    ),
                ]

            num = DocumentCounter.next_number(business.id, "party_adjustment", fy.id)
            je = post_journal_entry(
                business=business,
                effective_date=effective_date,
                description=desc_text,
                lines=j_lines,
                actor=actor,
                fiscal_year=fy,
                source_type="party_adjustment",
                source_id=adj.id,
                entry_role=JournalEntry.ROLE_PRIMARY,
                rule_code="P-25",
                is_manual=False,
                ip_address=ip_address,
            )

            adj.number = num
            adj.journal_entry = je
            adj.status = PartyAdjustment.STATUS_POSTED
            adj.posted_by = actor
            adj.posted_at = timezone.now()
            adj.save(
                update_fields=["number", "journal_entry", "status", "posted_by", "posted_at"]
            )
            verify_source_parity(business, "party_adjustment", adj.id)
            complete_idempotency_slot(slot, "party_adjustment", adj.id)

            record_audit_event(
                event_type="party_adjustment_posted",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=actor,
                resource_type="PartyAdjustment",
                resource_id=str(adj.pk),
                details={
                    "number": adj.number,
                    "party_id": party_obj.id,
                    "account_code": acc_code,
                    "direction": direction,
                    "amount_rial": amount_rial,
                },
                ip_address=ip_address,
            )
            return adj
    except ValidationError as exc:
        record_audit_event(
            event_type="party_adjustment_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="PartyAdjustment",
            details={"error": str(exc)},
            ip_address=ip_address,
        )
        raise


def reverse_party_adjustment(
    *,
    adjustment: PartyAdjustment,
    effective_date: datetime.date,
    reason: str,
    actor: User,
    ip_address: str | None = None,
) -> PartyAdjustment:
    """Fix-09: Reverse a posted PartyAdjustment (blocks if active allocations exist)."""
    business = adjustment.business
    require_business_permission(
        actor,
        business,
        PERM_REVERSE_DOCUMENT,
        resource_type="PartyAdjustment",
        resource_id=str(adjustment.pk),
        ip_address=ip_address,
        action_label="reverse_party_adjustment",
    )
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValidationError("ذکر دلیل معکوس‌کردن الزامی است.")
    if adjustment.status != PartyAdjustment.STATUS_POSTED:
        raise ValidationError("فقط سند تعدیل قطعی قابل معکوس‌کردن است.")
    if effective_date < adjustment.effective_date:
        raise ValidationError("تاریخ معکوس نمی‌تواند پیش از تاریخ سند تعدیل باشد.")
    if business.lock_date is not None and effective_date <= business.lock_date:
        raise ValidationError("تاریخ معکوس در بازه قفل‌شده قرار دارد.")

    pre_alloc_ids = list(
        Allocation.objects.filter(
            business=business,
            status=Allocation.STATUS_ACTIVE,
            source_type=Allocation.SOURCE_PARTY_ADJUSTMENT,
            source_id=adjustment.id,
        ).values_list("id", flat=True)
    ) + list(
        Allocation.objects.filter(
            business=business,
            status=Allocation.STATUS_ACTIVE,
            target_type=Allocation.TARGET_PARTY_ADJUSTMENT,
            target_id=adjustment.id,
        ).values_list("id", flat=True)
    )

    with transaction.atomic():
        acquire_posting_locks(
            business_id=business.id,
            fiscal_year_id=adjustment.fiscal_year_id,
            party_ids=[adjustment.party_id],
            party_adjustment_ids=[adjustment.id],
            allocation_ids=pre_alloc_ids,
        )
        locked_biz = Business.objects.get(pk=business.id)
        locked = PartyAdjustment.objects.get(pk=adjustment.pk)
        if locked.status != PartyAdjustment.STATUS_POSTED:
            raise ValidationError("این سند تعدیل پیش‌تر معکوس شده است.")
        if effective_date < locked.effective_date:
            raise ValidationError("تاریخ معکوس نمی‌تواند پیش از تاریخ سند تعدیل باشد.")
        if locked_biz.lock_date is not None and effective_date <= locked_biz.lock_date:
            raise ValidationError("تاریخ معکوس در بازه قفل‌شده قرار دارد.")
        has_active_alloc = (
            Allocation.objects.filter(
                business=business,
                status=Allocation.STATUS_ACTIVE,
                source_type=Allocation.SOURCE_PARTY_ADJUSTMENT,
                source_id=locked.id,
            ).exists()
            or Allocation.objects.filter(
                business=business,
                status=Allocation.STATUS_ACTIVE,
                target_type=Allocation.TARGET_PARTY_ADJUSTMENT,
                target_id=locked.id,
            ).exists()
        )
        if has_active_alloc:
            raise ValidationError("این سند اصلاح حساب دارای تسویهٔ فعال است؛ ابتدا تسویه‌های آن را لغو کنید.")

        reverse_journal_entry(
            entry=locked.journal_entry,
            effective_date=effective_date,
            reason=clean_reason,
            actor=actor,
            ip_address=ip_address,
            _domain_call=True,
        )
        locked.status = PartyAdjustment.STATUS_REVERSED
        locked.reversal_date = effective_date
        locked.save(update_fields=["status", "reversal_date"])
        verify_source_parity(business, "party_adjustment", locked.id)

        record_audit_event(
            event_type="party_adjustment_reversed",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=actor,
            resource_type="PartyAdjustment",
            resource_id=str(locked.pk),
            details={"reason": clean_reason, "number": locked.number},
            ip_address=ip_address,
        )
    adjustment.refresh_from_db()
    return adjustment


# ---------------------------------------------------------------- batch 3: document events
from apps.core.events import document_posted, document_voided, emits  # noqa: E402

post_cash_transaction = emits(document_posted, "cash_tx")(post_cash_transaction)
reverse_cash_transaction = emits(document_voided, "cash_tx", doc_kwarg="tx")(reverse_cash_transaction)
post_party_adjustment = emits(document_posted, "party_adjustment")(post_party_adjustment)
reverse_party_adjustment = emits(document_voided, "party_adjustment", doc_kwarg="adjustment")(reverse_party_adjustment)

"""Stage 7 cross-app Fiscal Year Pre-Close Checklist, Atomic Closing (P-19/P-20), and Reopen (Section 13 & T-23)."""

from __future__ import annotations

import datetime
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum

from apps.commerce.models import Invoice
from apps.core.models import AuditEvent, Business, SettingChange, User
from apps.core.permissions import PERM_LOCK_AND_CLOSE
from apps.core.services import record_audit_event, require_business_permission
from apps.core.types import format_jalali
from apps.inventory.models import StockBalance, StockCount
from apps.ledger.models import Account, FiscalYear, JournalEntry, JournalLine
from apps.ledger.reports import trial_balance_report
from apps.ledger.services import (
    next_closing_generation,
    post_closing_entry_p19,
    post_opening_carryforward_entry_p20,
    reverse_journal_entry,
)
from apps.reporting.reconciliation import control_reconciliation_report
from apps.treasury.models import CashMovement, CashTransaction, FinancialAccount, OpeningBatch
from apps.treasury.services import get_financial_account_balance


def _find_consecutive_next_fiscal_year(
    business: Business, fiscal_year: FiscalYear
) -> FiscalYear | None:
    expected_start = fiscal_year.end_date + datetime.timedelta(days=1)
    return FiscalYear.objects.filter(
        business=business, start_date=expected_start
    ).first()


def _collect_blocking_drafts(
    business: Business, fiscal_year: FiscalYear
) -> list[dict[str, Any]]:
    start, end = fiscal_year.start_date, fiscal_year.end_date
    drafts: list[dict[str, Any]] = []

    for je in JournalEntry.objects.filter(
        business=business, status=JournalEntry.STATUS_DRAFT
    ).filter(Q(fiscal_year=fiscal_year) | Q(effective_date__range=(start, end))).order_by("effective_date", "id"):
        drafts.append(
            {
                "app": "ledger",
                "model": "JournalEntry",
                "label": f"سند حسابداری پیش‌نویس #{je.id}",
                "effective_date": je.effective_date,
                "id": je.id,
            }
        )

    for sc in StockCount.objects.filter(
        business=business, status=StockCount.STATUS_DRAFT
    ).filter(Q(fiscal_year=fiscal_year) | Q(effective_date__range=(start, end))).order_by("effective_date", "id"):
        drafts.append(
            {
                "app": "inventory",
                "model": "StockCount",
                "label": f"شمارش انبار پیش‌نویس #{sc.id}",
                "effective_date": sc.effective_date,
                "id": sc.id,
            }
        )

    for inv in Invoice.objects.filter(
        business=business, status=Invoice.STATUS_DRAFT
    ).filter(Q(fiscal_year=fiscal_year) | Q(effective_date__range=(start, end))).select_related("party").order_by("effective_date", "id"):
        drafts.append(
            {
                "app": "commerce",
                "model": "Invoice",
                "label": f"{inv.get_invoice_type_display()} پیش‌نویس #{inv.id} ({inv.party.name})",
                "effective_date": inv.effective_date,
                "id": inv.id,
            }
        )

    for tx in CashTransaction.objects.filter(
        business=business, status=CashTransaction.STATUS_DRAFT
    ).filter(Q(fiscal_year=fiscal_year) | Q(effective_date__range=(start, end))).order_by("effective_date", "id"):
        drafts.append(
            {
                "app": "treasury",
                "model": "CashTransaction",
                "label": f"{tx.get_tx_type_display()} پیش‌نویس #{tx.id}",
                "effective_date": tx.effective_date,
                "id": tx.id,
            }
        )

    for ob in OpeningBatch.objects.filter(
        business=business, status=OpeningBatch.STATUS_DRAFT
    ).filter(Q(fiscal_year=fiscal_year) | Q(effective_date__range=(start, end))).order_by("effective_date", "id"):
        drafts.append(
            {
                "app": "treasury",
                "model": "OpeningBatch",
                "label": f"دسته افتتاحیه پیش‌نویس #{ob.id}",
                "effective_date": ob.effective_date,
                "id": ob.id,
            }
        )

    # Review 2026-12-13: drafts of the modules added later (payroll,
    # production) would be stranded in a closed year too. Imported lazily:
    # reporting must work with those modules switched off.
    from django.apps import apps as django_apps

    module_drafts = (
        ("payroll", "PayrollRun", "لیست حقوق پیش‌نویس"),
        ("production", "ProductionOrder", "کارت تولید پیش‌نویس"),
    )
    for app_label, model_name, label in module_drafts:
        try:
            model = django_apps.get_model(app_label, model_name)
        except LookupError:
            continue
        for obj in model.objects.filter(
            business=business, status=model.STATUS_DRAFT, effective_date__range=(start, end)
        ).order_by("effective_date", "id"):
            drafts.append(
                {
                    "app": app_label,
                    "model": model_name,
                    "label": f"{label} #{obj.id}",
                    "effective_date": obj.effective_date,
                    "id": obj.id,
                }
            )

    return drafts


def preview_close_fiscal_year(
    *,
    business: Business,
    fiscal_year: FiscalYear,
    actor: User,
    next_fiscal_year: FiscalYear | None = None,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Run Section 13 Pre-Close Checklist (blocking checks 1..3 + warning check 4)."""
    require_business_permission(
        actor,
        business,
        PERM_LOCK_AND_CLOSE,
        resource_type="FiscalYear",
        resource_id=str(fiscal_year.pk),
        ip_address=ip_address,
        action_label="preview_close_fiscal_year",
    )
    if fiscal_year.business_id != business.id:
        raise ValidationError("سال مالی متعلق به این کسب‌وکار نیست.")

    next_fy = next_fiscal_year or _find_consecutive_next_fiscal_year(business, fiscal_year)
    next_fy_valid = bool(
        next_fy is not None
        and next_fy.business_id == business.id
        and next_fy.start_date == fiscal_year.end_date + datetime.timedelta(days=1)
        and next_fy.status == FiscalYear.STATUS_OPEN
    )

    blocking_drafts = _collect_blocking_drafts(business, fiscal_year)

    # Check 2: Trial Balance balanced
    tb_agg = JournalLine.objects.filter(
        journal_entry__business=business,
        journal_entry__fiscal_year=fiscal_year,
        journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    tb_debit = int(tb_agg["d"] or 0)
    tb_credit = int(tb_agg["c"] or 0)
    tb_ok = tb_debit == tb_credit
    tb_totals = {"ending_debit": tb_debit, "ending_credit": tb_credit}
    if tb_ok:
        try:
            tb = trial_balance_report(
                fiscal_year=fiscal_year, level=Account.LEVEL_SUBSIDIARY, columns=6
            )
            tb_totals = tb["totals"]
            tb_ok = (
                tb_totals["ending_debit"] == tb_totals["ending_credit"]
                and tb_totals["period_debit"] == tb_totals["period_credit"]
            )
        except AssertionError:
            tb_ok = False

    # Check 3: Control Account Reconciliation (1101, 1102, 1103, 1104, 1106, 2101)
    reconciliation = control_reconciliation_report(fiscal_year=fiscal_year)
    reconciliation_ok = bool(reconciliation["all_reconciled"])
    mismatches = [it for it in reconciliation["items"] if not it.is_reconciled]

    # Check 4: Non-blocking Warnings (negative cash/bank, negative/provisional stock)
    negative_cash_accounts: list[dict[str, Any]] = []
    for fa in FinancialAccount.objects.filter(business=business).order_by("account_type", "name"):
        settled = get_financial_account_balance(fa, bucket=CashMovement.BUCKET_SETTLED)
        in_transit = get_financial_account_balance(fa, bucket=CashMovement.BUCKET_IN_TRANSIT)
        if settled < 0 or in_transit < 0:
            negative_cash_accounts.append(
                {
                    "id": fa.id,
                    "name": fa.name,
                    "account_type": fa.get_account_type_display(),
                    "settled_balance": settled,
                    "in_transit_balance": in_transit,
                }
            )

    negative_provisional_stock: list[dict[str, Any]] = []
    for bal in (
        StockBalance.objects.filter(business=business)
        .filter(Q(qty_milli__lt=0) | Q(uncovered_negative_qty_milli__gt=0))
        .select_related("item", "warehouse")
        .order_by("item__code")
    ):
        negative_provisional_stock.append(
            {
                "item_id": bal.item_id,
                "item_code": bal.item.code,
                "item_name": bal.item.name,
                "warehouse_name": bal.warehouse.name,
                "qty_milli": bal.qty_milli,
                "uncovered_negative_qty_milli": bal.uncovered_negative_qty_milli,
                "uncovered_negative_value_rial": bal.uncovered_negative_value_rial,
            }
        )

    # Review 2026-12-14 (M-H28): closing (P-19) and the next year's opening
    # (P-20) post on every account that still has a balance; an inactive one
    # is refused there, so say it here with the way out.
    inactive_with_balance: list[dict[str, Any]] = []
    for row in (
        JournalLine.objects.filter(
            journal_entry__business=business,
            journal_entry__fiscal_year=fiscal_year,
            journal_entry__status__in=(JournalEntry.STATUS_POSTED, JournalEntry.STATUS_REVERSED),
            account__is_active=False,
        )
        # Review 2026-12-14 (Gemini G-3): per detail, like the P-20 opening —
        # two details that cancel out still each need a line.
        .values("account__code", "account__name", "dimension_type", "dimension_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
        .order_by("account__code")
    ):
        diff = int(row["d"] or 0) - int(row["c"] or 0)
        if not diff:
            continue
        found = next((a for a in inactive_with_balance if a["code"] == row["account__code"]), None)
        if found is None:
            inactive_with_balance.append({"code": row["account__code"], "name": row["account__name"], "balance": diff})
        else:
            found["balance"] += diff

    warnings: list[str] = []
    if negative_cash_accounts:
        warnings.append(
            f"{len(negative_cash_accounts)} حساب صندوق/بانک دارای مانده منفی است."
        )
    if negative_provisional_stock:
        warnings.append(
            f"{len(negative_provisional_stock)} کالا دارای موجودی منفی یا بهای موقت پوشش‌نیافته است."
        )

    blocking_reasons: list[str] = []
    is_already_closed = fiscal_year.status == FiscalYear.STATUS_CLOSED
    if is_already_closed:
        blocking_reasons.append("این سال مالی پیش‌تر بسته شده است.")
    if not next_fy_valid:
        blocking_reasons.append(
            "یک سال مالی باز و پیوسته بلافاصله پس از این سال مالی (تاریخ شروع = فردای پایان این سال) الزامی است."
        )
    if blocking_drafts:
        blocking_reasons.append(
            f"{len(blocking_drafts)} سند/مدرک پیش‌نویس در بازه این سال مالی وجود دارد."
        )
    if inactive_with_balance:
        names = "، ".join(f"{a['code']} {a['name']}" for a in inactive_with_balance)
        blocking_reasons.append(
            f"این حساب‌ها غیرفعال‌اند ولی مانده دارند: {names}. "
            "از «حساب‌ها» دوباره فعالشان کنید تا سند بستن و افتتاحیه روی آن‌ها ثبت شود."
        )
    if not tb_ok:
        blocking_reasons.append("تراز آزمایشی سال مالی متوازن نیست.")
    if not reconciliation_ok:
        codes = "، ".join(m.code for m in mismatches)
        blocking_reasons.append(f"مغایرت در حساب‌های کنترلی ({codes}) وجود دارد.")

    return {
        "fiscal_year": fiscal_year,
        "next_fiscal_year": next_fy,
        "is_already_closed": is_already_closed,
        "has_valid_next_fy": next_fy_valid,
        "blocking_drafts": blocking_drafts,
        "trial_balance_ok": tb_ok,
        "trial_balance_totals": tb_totals,
        "reconciliation": reconciliation,
        "reconciliation_ok": reconciliation_ok,
        "mismatches": mismatches,
        "inactive_with_balance": inactive_with_balance,
        "negative_cash_accounts": negative_cash_accounts,
        "negative_provisional_stock": negative_provisional_stock,
        "has_warnings": bool(warnings),
        "warnings": warnings,
        "blocking_reasons": blocking_reasons,
        "can_close": not blocking_reasons,
    }


def close_fiscal_year(
    *,
    business: Business,
    fiscal_year: FiscalYear,
    actor: User,
    next_fiscal_year: FiscalYear | None = None,
    confirm_warnings: bool = False,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Atomically close fiscal_year (P-19), post P-20 opening carryforward in next_fy, and advance lock_date."""
    require_business_permission(
        actor,
        business,
        PERM_LOCK_AND_CLOSE,
        resource_type="FiscalYear",
        resource_id=str(fiscal_year.pk),
        ip_address=ip_address,
        action_label="close_fiscal_year",
    )

    try:
        with transaction.atomic():
            locked_biz = Business.objects.select_for_update().get(pk=business.pk)
            target_next = next_fiscal_year or _find_consecutive_next_fiscal_year(
                locked_biz, fiscal_year
            )
            lock_ids = sorted({fiscal_year.id} | ({target_next.id} if target_next is not None else set()))
            locked_fys = {
                f.id: f
                for f in FiscalYear.objects.select_for_update()
                .filter(business=locked_biz, id__in=lock_ids)
                .order_by("id")
            }
            fy_locked = locked_fys[fiscal_year.id]
            next_locked = locked_fys.get(target_next.id) if target_next is not None else None

            checklist = preview_close_fiscal_year(
                business=locked_biz,
                fiscal_year=fy_locked,
                actor=actor,
                next_fiscal_year=next_locked,
                ip_address=ip_address,
            )

            if checklist["blocking_reasons"]:
                raise ValidationError(" | ".join(checklist["blocking_reasons"]))

            if checklist["has_warnings"] and not confirm_warnings:
                raise ValidationError(
                    "بستن سال مالی دارای هشدار (مانده منفی نقد/انبار) نیازمند تأیید صریح مدیر است."
                )

            if fy_locked.status == FiscalYear.STATUS_CLOSED:
                raise ValidationError("این سال مالی پیش‌تر بسته شده است.")
            if next_locked is None or next_locked.status != FiscalYear.STATUS_OPEN:
                raise ValidationError("سال مالی بعدی باز نیست.")
            if next_locked.opening_entry_id is not None:
                raise ValidationError("سال مالی بعدی پیش‌تر دارای سند افتتاحیه است.")

            generation = next_closing_generation(locked_biz, fy_locked)
            p19 = post_closing_entry_p19(
                business=locked_biz,
                fiscal_year=fy_locked,
                generation=generation,
                actor=actor,
                ip_address=ip_address,
            )
            p20 = post_opening_carryforward_entry_p20(
                business=locked_biz,
                closed_fiscal_year=fy_locked,
                next_fiscal_year=next_locked,
                generation=generation,
                actor=actor,
                ip_address=ip_address,
            )

            fy_locked.closing_entry = p19
            fy_locked.status = FiscalYear.STATUS_CLOSED
            fy_locked.save(update_fields=["closing_entry", "status"])

            next_locked.opening_entry = p20
            next_locked.save(update_fields=["opening_entry"])

            old_lock = locked_biz.lock_date
            new_lock = fy_locked.end_date if old_lock is None else max(old_lock, fy_locked.end_date)
            if new_lock != old_lock:
                locked_biz.lock_date = new_lock
                locked_biz.save(update_fields=["lock_date", "updated_at"])
                SettingChange.objects.create(
                    business=locked_biz,
                    actor=actor,
                    setting_key="lock_date",
                    old_value=old_lock.isoformat() if old_lock else None,
                    new_value=new_lock.isoformat(),
                    reason=f"بستن خودکار سال مالی {fy_locked.name}",
                )

            record_audit_event(
                event_type="fiscal_year_closed",
                status=AuditEvent.STATUS_SUCCESS,
                business=locked_biz,
                actor=actor,
                resource_type="FiscalYear",
                resource_id=str(fy_locked.pk),
                flags=["closing_warnings_confirmed"] if checklist["has_warnings"] else [],
                details={
                    "fiscal_year_id": fy_locked.id,
                    "next_fiscal_year_id": next_locked.id,
                    "generation": generation,
                    "p19_entry_id": p19.id if p19 else None,
                    "p19_number": p19.number if p19 else None,
                    "p20_entry_id": p20.id if p20 else None,
                    "p20_number": p20.number if p20 else None,
                    "new_lock_date": new_lock.isoformat(),
                    "negative_cash_accounts": checklist["negative_cash_accounts"],
                    "negative_provisional_stock": checklist["negative_provisional_stock"],
                },
                ip_address=ip_address,
            )
    except ValidationError as exc:
        record_audit_event(
            event_type="fiscal_year_close_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="FiscalYear",
            resource_id=str(fiscal_year.pk),
            details={"error": str(exc)},
            ip_address=ip_address,
        )
        raise

    fiscal_year.refresh_from_db()
    next_locked.refresh_from_db()
    business.refresh_from_db()
    return {
        "fiscal_year": fiscal_year,
        "next_fiscal_year": next_locked,
        "generation": generation,
        "p19": p19,
        "p20": p20,
        "lock_date": business.lock_date,
        "checklist": checklist,
    }


def reopen_fiscal_year(
    *,
    business: Business,
    fiscal_year: FiscalYear,
    reason: str,
    actor: User,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Atomically reopen a closed FiscalYear by reversing P-19 & P-20 and stepping back lock_date."""
    require_business_permission(
        actor,
        business,
        PERM_LOCK_AND_CLOSE,
        resource_type="FiscalYear",
        resource_id=str(fiscal_year.pk),
        ip_address=ip_address,
        action_label="reopen_fiscal_year",
    )

    clean_reason = (reason or "").strip()
    if not clean_reason:
        record_audit_event(
            event_type="fiscal_year_reopen_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="FiscalYear",
            resource_id=str(fiscal_year.pk),
            details={"error": "دلیل بازکردن سال مالی الزامی است."},
            ip_address=ip_address,
        )
        raise ValidationError("ذکر دلیل برای بازکردن سال مالی بسته الزامی است.")

    if fiscal_year.business_id != business.id:
        raise ValidationError("سال مالی متعلق به این کسب‌وکار نیست.")

    if fiscal_year.status != FiscalYear.STATUS_CLOSED:
        record_audit_event(
            event_type="fiscal_year_reopen_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="FiscalYear",
            resource_id=str(fiscal_year.pk),
            details={"error": "فقط سال مالی بسته قابل بازگشایی است."},
            ip_address=ip_address,
        )
        raise ValidationError("فقط سال مالی بسته قابل بازگشایی است.")

    next_fy = _find_consecutive_next_fiscal_year(business, fiscal_year)
    if next_fy is not None and next_fy.status == FiscalYear.STATUS_CLOSED:
        record_audit_event(
            event_type="fiscal_year_reopen_rejected",
            status=AuditEvent.STATUS_REJECTED,
            business=business,
            actor=actor,
            resource_type="FiscalYear",
            resource_id=str(fiscal_year.pk),
            details={"error": "سال مالی بعدی بسته است و ابتدا باید باز شود."},
            ip_address=ip_address,
        )
        raise ValidationError("سال مالی بعدی بسته است؛ ابتدا باید سال مالی بعدی را باز کنید.")

    with transaction.atomic():
        locked_biz = Business.objects.select_for_update().get(pk=business.pk)
        lock_ids = [fiscal_year.id] + ([next_fy.id] if next_fy is not None else [])
        locked_fys = {
            f.id: f
            for f in FiscalYear.objects.select_for_update()
            .filter(business=locked_biz, id__in=lock_ids)
            .order_by("id")
        }
        fy_locked = locked_fys[fiscal_year.id]
        next_locked = locked_fys[next_fy.id] if next_fy is not None else None

        if fy_locked.status != FiscalYear.STATUS_CLOSED:
            raise ValidationError("این سال مالی بسته نیست.")
        if next_locked is not None and next_locked.status == FiscalYear.STATUS_CLOSED:
            raise ValidationError("سال مالی بعدی بسته است؛ ابتدا باید سال مالی بعدی را باز کنید.")

        # Step lock_date back to previous closed year's end_date (or None) before reversing P-19
        prev_closed = (
            FiscalYear.objects.filter(
                business=locked_biz,
                status=FiscalYear.STATUS_CLOSED,
                end_date__lt=fy_locked.start_date,
            )
            .order_by("-end_date")
            .first()
        )
        old_lock = locked_biz.lock_date
        new_lock = prev_closed.end_date if prev_closed is not None else None
        # Review 2026-12-13: a lock date the manager set by hand beyond this
        # year's end is not this year's closing lock; reopening must not
        # silently unlock that later period too.
        if old_lock is not None and old_lock > fy_locked.end_date:
            raise ValidationError(
                f"تاریخ قفل دستی ({format_jalali(old_lock)}) بعد از پایان این سال است؛ "
                "اول در تنظیمات تاریخ قفل را تا پایان همین سال عقب ببرید و بعد سال را باز کنید."
            )
        if old_lock != new_lock:
            locked_biz.lock_date = new_lock
            locked_biz.save(update_fields=["lock_date", "updated_at"])
            SettingChange.objects.create(
                business=locked_biz,
                actor=actor,
                setting_key="lock_date",
                old_value=old_lock.isoformat() if old_lock else None,
                new_value=new_lock.isoformat() if new_lock else None,
                reason=f"بازکردن سال مالی {fy_locked.name}: {clean_reason}",
            )

        # Open year status so reverse_journal_entry can post reversal inside fy_locked
        fy_locked.status = FiscalYear.STATUS_OPEN
        fy_locked.save(update_fields=["status"])

        rev_p19 = None
        if fy_locked.closing_entry_id is not None:
            orig_p19 = JournalEntry.objects.get(pk=fy_locked.closing_entry_id)
            if orig_p19.status == JournalEntry.STATUS_POSTED:
                rev_p19 = reverse_journal_entry(
                    entry=orig_p19,
                    effective_date=fy_locked.end_date,
                    reason=f"بازکردن سال مالی {fy_locked.name}: {clean_reason}",
                    actor=actor,
                    ip_address=ip_address,
                    _domain_call=True,
                )

        rev_p20 = None
        if next_locked is not None and next_locked.opening_entry_id is not None:
            orig_p20 = JournalEntry.objects.get(pk=next_locked.opening_entry_id)
            if orig_p20.status == JournalEntry.STATUS_POSTED:
                rev_p20 = reverse_journal_entry(
                    entry=orig_p20,
                    effective_date=next_locked.start_date,
                    reason=f"بازکردن سال مالی قبل ({fy_locked.name}): {clean_reason}",
                    actor=actor,
                    ip_address=ip_address,
                    _domain_call=True,
                )

        fy_locked.closing_entry = None
        fy_locked.save(update_fields=["closing_entry"])
        if next_locked is not None:
            next_locked.opening_entry = None
            next_locked.save(update_fields=["opening_entry"])

        record_audit_event(
            event_type="fiscal_year_reopened",
            status=AuditEvent.STATUS_SUCCESS,
            business=locked_biz,
            actor=actor,
            resource_type="FiscalYear",
            resource_id=str(fy_locked.pk),
            details={
                "fiscal_year_id": fy_locked.id,
                "reason": clean_reason,
                "p19_reversal_id": rev_p19.id if rev_p19 else None,
                "p20_reversal_id": rev_p20.id if rev_p20 else None,
                "new_lock_date": new_lock.isoformat() if new_lock else None,
            },
            ip_address=ip_address,
        )

    fiscal_year.refresh_from_db()
    if next_fy is not None:
        next_fy.refresh_from_db()
    business.refresh_from_db()
    return {
        "fiscal_year": fiscal_year,
        "next_fiscal_year": next_fy,
        "p19_reversal": rev_p19,
        "p20_reversal": rev_p20,
        "lock_date": business.lock_date,
    }

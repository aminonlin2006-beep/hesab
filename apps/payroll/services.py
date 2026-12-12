"""Payroll calculation and balanced posting (P-35, docs/payroll-decision.md)."""

from __future__ import annotations

import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.locking import acquire_posting_locks
from apps.core.models import Business, User
from apps.core.services import require_business_permission
from apps.ledger.models import Account, JournalEntry
from apps.ledger.services import (
    JournalLineInput,
    create_subsidiary_account,
    post_journal_entry,
    reverse_journal_entry,
)
from apps.payroll.models import (
    DEFAULT_TAX_BRACKETS,
    Employee,
    PayrollParameter,
    PayrollRun,
    Payslip,
)

PERM_PAYROLL = "manage_settings"  # manager-only until module perms join role defaults
RULE_CODE = "P-35"

# Accounts created on first posting through the official ledger service.
PAYROLL_ACCOUNTS = (
    ("21", "2107", "حقوق پرداختنی", Account.BALANCE_CREDIT),
    ("21", "2108", "بیمهٔ پرداختنی", Account.BALANCE_CREDIT),
    ("21", "2109", "مالیات حقوق پرداختنی", Account.BALANCE_CREDIT),
    ("61", "6109", "بیمهٔ سهم کارفرما", Account.BALANCE_DEBIT),
)


def _round(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _prorate(monthly: int, days_worked: int, days_in_month: int) -> int:
    return _round(Decimal(monthly) * days_worked / days_in_month)


def _percent(amount: int, percent: int) -> int:
    return _round(Decimal(amount) * percent / 100)


def get_or_create_parameter(business: Business, year: int) -> PayrollParameter:
    param, _ = PayrollParameter.objects.get_or_create(
        business=business, year=year, defaults={"tax_brackets": DEFAULT_TAX_BRACKETS}
    )
    if not param.tax_brackets:
        param.tax_brackets = DEFAULT_TAX_BRACKETS
        param.save(update_fields=["tax_brackets"])
    return param


def tax_for(tax_base: int, brackets: list) -> int:
    """Progressive monthly salary tax; each slice taxed only at its own rate."""
    tax = Decimal(0)
    lower = 0
    for upper, rate in brackets:
        if tax_base <= lower:
            break
        slice_top = tax_base if upper is None else min(tax_base, int(upper))
        if slice_top > lower:
            tax += Decimal(slice_top - lower) * Decimal(int(rate)) / 100
        if upper is None:
            break
        lower = int(upper)
    return _round(tax)


def calculate_payslip(
    employee: Employee, param: PayrollParameter, *, days_worked: int, days_in_month: int
) -> dict:
    if days_worked < 0 or days_worked > days_in_month:
        raise ValidationError("روزهای کارکرد نمی‌تواند بیشتر از روزهای ماه باشد.")
    housing = housing_insurable = bon = consumable = married = child = seniority = 0
    if employee.wage_type == Employee.WAGE_LABOUR:
        base = param.min_daily_wage_rial * days_worked
        housing = _prorate(param.housing_monthly_rial, days_worked, days_in_month)
        # Insurable housing is a separate, unclear-status parameter; it can
        # never exceed the housing actually paid. Default equals the paid
        # amount, so default behaviour is unchanged.
        housing_insurable = min(
            _prorate(param.housing_insurable_monthly_rial, days_worked, days_in_month),
            housing,
        )
        bon = _prorate(param.bon_monthly_rial, days_worked, days_in_month)
        # Separate from bon (bon stays at its own parameter); default zero
        # until the official notification is clear.
        consumable = _prorate(
            param.consumable_allowance_monthly_rial, days_worked, days_in_month
        )
        if employee.is_married:
            married = _prorate(param.married_monthly_rial, days_worked, days_in_month)
        child = _prorate(
            param.child_monthly_rial * employee.eligible_children, days_worked, days_in_month
        )
        if employee.seniority_eligible:
            seniority = _prorate(param.seniority_monthly_rial, days_worked, days_in_month)
    else:
        base = _prorate(employee.agreed_monthly_rial, days_worked, days_in_month)
    extra = _prorate(employee.extra_allowances_monthly_rial, days_worked, days_in_month)
    gross = base + seniority + housing + bon + consumable + married + child + extra

    insurance_base = employee_insurance = employer_insurance = unemployment = 0
    if employee.is_insured and days_worked:
        floor = param.min_daily_wage_rial * days_worked
        cap = param.min_daily_wage_rial * param.insurance_cap_multiple * days_worked
        # Child allowance and the consumables allowance are not insurable;
        # housing enters only through its insurable parameter, not the full
        # paid amount.
        insurable = gross - child - consumable - housing + housing_insurable
        insurance_base = min(max(insurable, floor), cap)
        employee_insurance = _percent(insurance_base, param.employee_insurance_percent)
        if not param.employer_insurance_exempt:
            employer_insurance = _percent(insurance_base, param.employer_insurance_percent)
            unemployment = _percent(insurance_base, param.unemployment_percent)

    # The consumables allowance is deliberately NOT subtracted here: no
    # established rule exempts it from the salary-tax base automatically.
    tax_base = max(gross - housing - bon - married - child - employee_insurance, 0)
    tax = tax_for(tax_base, param.tax_brackets or DEFAULT_TAX_BRACKETS) if employee.tax_applies else 0
    other = employee.other_deductions_monthly_rial
    net = gross - employee_insurance - tax - other
    if net < 0:
        raise ValidationError(f"خالص پرداختی {employee.full_name} منفی می‌شود؛ کسور را بررسی کنید.")
    return {
        "days_worked": days_worked,
        "base_wage_rial": base,
        "seniority_rial": seniority,
        "housing_rial": housing,
        "housing_insurable_rial": housing_insurable,
        "bon_rial": bon,
        "consumable_allowance_rial": consumable,
        "married_rial": married,
        "child_rial": child,
        "extra_allowances_rial": extra,
        "gross_rial": gross,
        "insurance_base_rial": insurance_base,
        "employee_insurance_rial": employee_insurance,
        "employer_insurance_rial": employer_insurance,
        "unemployment_rial": unemployment,
        "tax_base_rial": tax_base,
        "tax_rial": tax,
        "other_deductions_rial": other,
        "net_rial": net,
    }


@transaction.atomic
def build_run(
    *,
    business: Business,
    actor: User,
    year: int,
    month: int,
    days_in_month: int,
    effective_date: datetime.date,
    days_worked_by_employee: dict[int, int] | None = None,
) -> PayrollRun:
    """Create or rebuild the draft monthly list automatically for active employees."""
    require_business_permission(
        actor, business, PERM_PAYROLL, resource_type="PayrollRun", action_label="build_payroll_run"
    )
    existing = (
        PayrollRun.objects.filter(business=business, year=year, month=month)
        .exclude(status=PayrollRun.STATUS_REVERSED)
        .first()
    )
    if existing and existing.status == PayrollRun.STATUS_POSTED:
        raise ValidationError("لیست حقوق این ماه ثبت قطعی شده و قابل بازسازی نیست.")
    param = get_or_create_parameter(business, year)
    run = existing or PayrollRun(
        business=business,
        parameter=param,
        year=year,
        month=month,
        created_by=actor,
    )
    run.parameter = param
    run.days_in_month = days_in_month
    run.effective_date = effective_date
    run.status = PayrollRun.STATUS_DRAFT
    run.save()
    run.payslips.all().delete()
    days_map = days_worked_by_employee or {}
    slips = []
    for employee in Employee.objects.filter(business=business, is_active=True):
        days = days_map.get(employee.pk, days_in_month)
        slips.append(
            Payslip(
                run=run,
                employee=employee,
                **calculate_payslip(
                    employee, param, days_worked=days, days_in_month=days_in_month
                ),
            )
        )
    Payslip.objects.bulk_create(slips)
    return run


def run_totals(run: PayrollRun) -> dict[str, int]:
    agg = run.payslips.aggregate(
        gross=Sum("gross_rial"),
        employee_insurance=Sum("employee_insurance_rial"),
        employer_insurance=Sum("employer_insurance_rial"),
        unemployment=Sum("unemployment_rial"),
        tax=Sum("tax_rial"),
        other=Sum("other_deductions_rial"),
        net=Sum("net_rial"),
    )
    return {k: int(v or 0) for k, v in agg.items()}


def _ensure_accounts(business: Business, actor: User) -> None:
    existing = set(
        Account.objects.filter(
            business=business, code__in=[code for _, code, _, _ in PAYROLL_ACCOUNTS]
        ).values_list("code", flat=True)
    )
    for parent_code, code, name, balance in PAYROLL_ACCOUNTS:
        if code not in existing:
            create_subsidiary_account(
                business=business,
                parent_code=parent_code,
                code=code,
                name=name,
                normal_balance=balance,
                actor=actor,
            )


@transaction.atomic
def post_run(*, run: PayrollRun, actor: User) -> JournalEntry:
    require_business_permission(
        actor, run.business, PERM_PAYROLL, resource_type="PayrollRun",
        resource_id=str(run.pk), action_label="post_payroll_run",
    )
    if run.status != PayrollRun.STATUS_DRAFT:
        raise ValidationError("فقط لیست پیش‌نویس قابل ثبت قطعی است.")
    acquire_posting_locks(business_id=run.business_id)
    if not run.payslips.exists():
        raise ValidationError("لیست حقوق خالی است؛ اول کارمند فعال ثبت کنید.")
    totals = run_totals(run)
    _ensure_accounts(run.business, actor)
    employer_share = totals["employer_insurance"] + totals["unemployment"]
    insurance_total = totals["employee_insurance"] + employer_share
    lines = [
        JournalLineInput("6101", debit=totals["gross"], description="حقوق و دستمزد ماهانه", rule_code=RULE_CODE),
        JournalLineInput("6109", debit=employer_share, description="بیمهٔ سهم کارفرما و بیکاری", rule_code=RULE_CODE),
        JournalLineInput("2107", credit=totals["net"], description="خالص حقوق پرداختنی", rule_code=RULE_CODE),
        JournalLineInput("2108", credit=insurance_total, description="حق بیمهٔ پرداختنی", rule_code=RULE_CODE),
        JournalLineInput("2109", credit=totals["tax"], description="مالیات حقوق پرداختنی", rule_code=RULE_CODE),
        JournalLineInput("2102", credit=totals["other"], description="سایر کسور حقوق", rule_code=RULE_CODE),
    ]
    lines = [line for line in lines if line.debit or line.credit]
    entry = post_journal_entry(
        business=run.business,
        effective_date=run.effective_date,
        description=f"لیست حقوق {run.year}/{run.month}",
        lines=lines,
        actor=actor,
        source_type="payroll_run",
        source_id=run.pk,
        rule_code=RULE_CODE,
        is_manual=False,
        idempotency_key=f"payroll-run-{run.pk}",
    )
    run.status = PayrollRun.STATUS_POSTED
    run.journal_entry = entry
    run.posted_at = timezone.now()
    run.save(update_fields=["status", "journal_entry", "posted_at"])
    return entry


@transaction.atomic
def reverse_run(*, run: PayrollRun, actor: User, effective_date: datetime.date, reason: str) -> JournalEntry:
    require_business_permission(
        actor, run.business, PERM_PAYROLL, resource_type="PayrollRun",
        resource_id=str(run.pk), action_label="reverse_payroll_run",
    )
    if run.status != PayrollRun.STATUS_POSTED or run.journal_entry_id is None:
        raise ValidationError("فقط لیست ثبت‌شده قابل برگشت است.")
    acquire_posting_locks(business_id=run.business_id)
    reversal = reverse_journal_entry(
        entry=run.journal_entry,
        effective_date=effective_date,
        reason=reason,
        actor=actor,
        _domain_call=True,
    )
    run.status = PayrollRun.STATUS_REVERSED
    run.save(update_fields=["status"])
    return reversal

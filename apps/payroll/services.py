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
    PayrollPayment,
    PayrollRun,
    Payslip,
    ProductionLaborLink,
)

PERM_PAYROLL = "manage_settings"  # manager-only until module perms join role defaults
RULE_CODE = "P-35"

# Accounts created on first posting through the official ledger service.
PAYROLL_ACCOUNTS = (
    ("21", "2107", "حقوق پرداختنی", Account.BALANCE_CREDIT),
    ("21", "2108", "بیمهٔ پرداختنی", Account.BALANCE_CREDIT),
    ("21", "2109", "مالیات حقوق پرداختنی", Account.BALANCE_CREDIT),
    ("61", "6109", "بیمهٔ سهم کارفرما", Account.BALANCE_DEBIT),
    ("61", "6110", "عیدی و پاداش پایان سال", Account.BALANCE_DEBIT),
    ("21", "2110", "ذخیرهٔ عیدی پرداختنی", Account.BALANCE_CREDIT),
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


def _daily_wage(employee: Employee, param: PayrollParameter) -> int:
    if employee.wage_type == Employee.WAGE_LABOUR:
        return param.min_daily_wage_rial
    return _round(Decimal(employee.agreed_monthly_rial) / 30)


def eid_annual_amount(employee: Employee, param: PayrollParameter, *, months_worked: int = 12) -> int:
    """Eid per 1370 law (digest-payroll 3.1.4): eid_days of last wage,
    pro-rated by months worked, capped at eid_cap_days of minimum wage
    (monthly cap = cap/12)."""
    if months_worked < 0 or months_worked > 12:
        raise ValidationError("ماه‌های کارکرد عیدی باید بین صفر و دوازده باشد.")
    raw = _round(Decimal(_daily_wage(employee, param)) * param.eid_days * months_worked / 12)
    cap = _round(Decimal(param.min_daily_wage_rial) * param.eid_cap_days * months_worked / 12)
    return min(raw, cap)


def calculate_payslip(
    employee: Employee, param: PayrollParameter, *, days_worked: int, days_in_month: int,
    overtime_hours_milli: int = 0, night_hours_milli: int = 0, holiday_days: int = 0,
    paid_leave_days: int = 0, sick_leave_days: int = 0, unpaid_leave_days: int = 0,
) -> dict:
    if days_worked < 0 or days_worked > days_in_month:
        raise ValidationError("روزهای کارکرد نمی‌تواند بیشتر از روزهای ماه باشد.")
    if min(overtime_hours_milli, night_hours_milli, holiday_days,
           paid_leave_days, sick_leave_days, unpaid_leave_days) < 0:
        raise ValidationError("کارکرد و مرخصی نمی‌تواند منفی باشد.")
    if days_worked + paid_leave_days + sick_leave_days + unpaid_leave_days > days_in_month:
        raise ValidationError("جمع کارکرد و مرخصی‌ها از روزهای ماه بیشتر است.")
    # Paid leave is paid like a worked day (art. 64); sick days are paid only
    # at the explicit parameter percent (default zero, uncertain); unpaid
    # leave is not paid. Premiums below are insurable and taxable.
    paid_days = days_worked + paid_leave_days
    sick_paid_days = Decimal(sick_leave_days) * param.sick_paid_percent / 100
    effective_days = Decimal(paid_days) + sick_paid_days
    housing = housing_insurable = bon = consumable = married = child = seniority = 0
    if employee.wage_type == Employee.WAGE_LABOUR:
        base = _round(Decimal(param.min_daily_wage_rial) * effective_days)
        housing = _prorate(param.housing_monthly_rial, paid_days, days_in_month)
        # Insurable housing is a separate, unclear-status parameter; it can
        # never exceed the housing actually paid. Default equals the paid
        # amount, so default behaviour is unchanged.
        housing_insurable = min(
            _prorate(param.housing_insurable_monthly_rial, paid_days, days_in_month),
            housing,
        )
        bon = _prorate(param.bon_monthly_rial, paid_days, days_in_month)
        # Separate from bon (bon stays at its own parameter); default zero
        # until the official notification is clear.
        consumable = _prorate(
            param.consumable_allowance_monthly_rial, days_worked, days_in_month
        )
        if employee.is_married:
            married = _prorate(param.married_monthly_rial, paid_days, days_in_month)
        child = _prorate(
            param.child_monthly_rial * employee.eligible_children, paid_days, days_in_month
        )
        if employee.seniority_eligible:
            seniority = _prorate(param.seniority_monthly_rial, paid_days, days_in_month)
    else:
        base = _round(Decimal(employee.agreed_monthly_rial) * effective_days / days_in_month)
    extra = _prorate(employee.extra_allowances_monthly_rial, paid_days, days_in_month)
    # Premiums: overtime/night/holiday (arts. 59/58/62, digest-payroll 3.1.2).
    monthly_wage = (param.min_daily_wage_rial * 30
                    if employee.wage_type == Employee.WAGE_LABOUR
                    else employee.agreed_monthly_rial)
    hourly = Decimal(monthly_wage) / max(param.monthly_hours_divisor, 1)
    overtime = _round(hourly * (100 + param.overtime_percent) / 100
                      * Decimal(overtime_hours_milli) / 1000)
    night = _round(hourly * param.night_percent / 100
                   * Decimal(night_hours_milli) / 1000)
    holiday = _round(Decimal(_daily_wage(employee, param)) * param.holiday_percent / 100
                     * holiday_days)
    gross = (base + seniority + housing + bon + consumable + married + child + extra
             + overtime + night + holiday)
    eid_accrual = _round(Decimal(eid_annual_amount(employee, param)) / 12
                         * paid_days / days_in_month) if paid_days else 0

    insurance_base = employee_insurance = employer_insurance = unemployment = 0
    if employee.is_insured and paid_days:
        floor = param.min_daily_wage_rial * paid_days
        cap = param.min_daily_wage_rial * param.insurance_cap_multiple * paid_days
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
        "overtime_hours_milli": overtime_hours_milli,
        "night_hours_milli": night_hours_milli,
        "holiday_days": holiday_days,
        "paid_leave_days": paid_leave_days,
        "sick_leave_days": sick_leave_days,
        "unpaid_leave_days": unpaid_leave_days,
        "overtime_rial": overtime,
        "night_rial": night,
        "holiday_rial": holiday,
        "eid_accrual_rial": eid_accrual,
        "eid_rial": 0,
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
    attendance_by_employee: dict[int, dict] | None = None,
) -> PayrollRun:
    """Create or rebuild the draft monthly list automatically for active employees."""
    require_business_permission(
        actor, business, PERM_PAYROLL, resource_type="PayrollRun", action_label="build_payroll_run"
    )
    existing = (
        PayrollRun.objects.filter(business=business, year=year, month=month,
                                  kind=PayrollRun.KIND_MONTHLY)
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
    attendance = attendance_by_employee or {}
    slips = []
    for employee in Employee.objects.filter(business=business, is_active=True):
        att = dict(attendance.get(employee.pk) or {})
        days = att.pop("days_worked", days_map.get(employee.pk, days_in_month))
        slips.append(
            Payslip(
                run=run,
                employee=employee,
                **calculate_payslip(
                    employee, param, days_worked=days, days_in_month=days_in_month, **att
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
        eid_accrual=Sum("eid_accrual_rial"),
        eid=Sum("eid_rial"),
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
    if run.kind == PayrollRun.KIND_EID:
        # Eid payment: draw the monthly reserve first, expense the rest.
        accrued = int(Payslip.objects.filter(
            run__business=run.business, run__year=run.year,
            run__kind=PayrollRun.KIND_MONTHLY, run__status=PayrollRun.STATUS_POSTED,
        ).aggregate(t=Sum("eid_accrual_rial"))["t"] or 0)
        already_paid = int(Payslip.objects.filter(
            run__business=run.business, run__year=run.year,
            run__kind=PayrollRun.KIND_EID, run__status=PayrollRun.STATUS_POSTED,
        ).aggregate(t=Sum("eid_rial"))["t"] or 0)
        reserve_draw = max(min(accrued - already_paid, totals["eid"]), 0)
        lines = [
            JournalLineInput("2110", debit=reserve_draw, description="برداشت از ذخیرهٔ عیدی", rule_code=RULE_CODE),
            JournalLineInput("6110", debit=totals["eid"] - reserve_draw, description="عیدی و پاداش پایان سال", rule_code=RULE_CODE),
            JournalLineInput("6109", debit=employer_share, description="بیمهٔ سهم کارفرما (مازاد عیدی)", rule_code=RULE_CODE),
            JournalLineInput("2107", credit=totals["net"], description="خالص عیدی پرداختنی", rule_code=RULE_CODE),
            JournalLineInput("2108", credit=insurance_total, description="حق بیمهٔ پرداختنی", rule_code=RULE_CODE),
            JournalLineInput("2109", credit=totals["tax"], description="مالیات عیدی پرداختنی", rule_code=RULE_CODE),
            JournalLineInput("2102", credit=totals["other"], description="سایر کسور عیدی", rule_code=RULE_CODE),
        ]
        lines = [line for line in lines if line.debit or line.credit]
        entry = post_journal_entry(
            business=run.business, effective_date=run.effective_date,
            description=f"عیدی و پاداش پایان سال {run.year}", lines=lines, actor=actor,
            source_type="payroll_run", source_id=run.pk, rule_code=RULE_CODE,
            is_manual=False, idempotency_key=f"payroll-run-{run.pk}",
        )
        run.status = PayrollRun.STATUS_POSTED
        run.journal_entry = entry
        run.posted_at = timezone.now()
        run.save(update_fields=["status", "journal_entry", "posted_at"])
        return entry
    lines = [
        JournalLineInput("6101", debit=totals["gross"], description="حقوق و دستمزد ماهانه", rule_code=RULE_CODE),
        JournalLineInput("6110", debit=totals["eid_accrual"], description="ذخیرهٔ ماهانهٔ عیدی", rule_code=RULE_CODE),
        JournalLineInput("2110", credit=totals["eid_accrual"], description="ذخیرهٔ عیدی پرداختنی", rule_code=RULE_CODE),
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
    if run.payments.filter(status=PayrollPayment.STATUS_POSTED).exists():
        raise ValidationError("اول پرداخت‌های این لیست را برگشت بزنید.")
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


@transaction.atomic
def build_eid_run(*, business: Business, actor: User, year: int,
                  effective_date: datetime.date,
                  months_worked_by_employee: dict[int, int] | None = None) -> PayrollRun:
    """Year-end Eid list: tax exempt up to the parameter, insurance only on
    the excess over the legal cap when the uncertain parameter says so."""
    require_business_permission(
        actor, business, PERM_PAYROLL, resource_type="PayrollRun", action_label="build_eid_run"
    )
    existing = (PayrollRun.objects.filter(business=business, year=year, month=12,
                                          kind=PayrollRun.KIND_EID)
                .exclude(status=PayrollRun.STATUS_REVERSED).first())
    if existing and existing.status == PayrollRun.STATUS_POSTED:
        raise ValidationError("لیست عیدی این سال ثبت قطعی شده است.")
    param = get_or_create_parameter(business, year)
    run = existing or PayrollRun(business=business, parameter=param, year=year, month=12,
                                 kind=PayrollRun.KIND_EID, created_by=actor)
    run.parameter = param
    run.days_in_month = 30
    run.effective_date = effective_date
    run.status = PayrollRun.STATUS_DRAFT
    run.save()
    run.payslips.all().delete()
    months_map = months_worked_by_employee or {}
    slips = []
    for employee in Employee.objects.filter(business=business, is_active=True):
        eid = eid_annual_amount(employee, param,
                                months_worked=months_map.get(employee.pk, 12))
        excess = max(eid - param.min_daily_wage_rial * param.eid_cap_days, 0)
        insurance_base = excess if (employee.is_insured and param.eid_excess_insurable) else 0
        emp_ins = _percent(insurance_base, param.employee_insurance_percent)
        er_ins = unemp = 0
        if insurance_base and not param.employer_insurance_exempt:
            er_ins = _percent(insurance_base, param.employer_insurance_percent)
            unemp = _percent(insurance_base, param.unemployment_percent)
        tax_base = max(eid - param.eid_tax_exempt_rial - emp_ins, 0)
        tax = tax_for(tax_base, param.tax_brackets or DEFAULT_TAX_BRACKETS) if employee.tax_applies else 0
        slips.append(Payslip(
            run=run, employee=employee, days_worked=0, gross_rial=eid, eid_rial=eid,
            insurance_base_rial=insurance_base, employee_insurance_rial=emp_ins,
            employer_insurance_rial=er_ins, unemployment_rial=unemp,
            tax_base_rial=tax_base, tax_rial=tax, net_rial=eid - emp_ins - tax,
        ))
    Payslip.objects.bulk_create(slips)
    return run


PAYABLE_BY_KIND = {
    PayrollPayment.KIND_NET: "2107",
    PayrollPayment.KIND_INSURANCE: "2108",
    PayrollPayment.KIND_TAX: "2109",
}


def run_obligation(run: PayrollRun, kind: str) -> int:
    totals = run_totals(run)
    if kind == PayrollPayment.KIND_NET:
        return totals["net"]
    if kind == PayrollPayment.KIND_INSURANCE:
        return (totals["employee_insurance"] + totals["employer_insurance"]
                + totals["unemployment"])
    if kind == PayrollPayment.KIND_TAX:
        return totals["tax"]
    raise ValidationError("نوع پرداخت نامعتبر است.")


def run_remaining(run: PayrollRun, kind: str) -> int:
    paid = int(run.payments.filter(kind=kind, status=PayrollPayment.STATUS_POSTED)
               .aggregate(t=Sum("amount_rial"))["t"] or 0)
    return run_obligation(run, kind) - paid


@transaction.atomic
def pay_run_obligation(*, run: PayrollRun, actor: User, kind: str, financial_account,
                       effective_date: datetime.date, amount_rial: int | None = None) -> PayrollPayment:
    """Pay net/insurance/tax from treasury, closing 2107/2108/2109."""
    from apps.treasury.models import CashMovement, FinancialAccount

    require_business_permission(
        actor, run.business, PERM_PAYROLL, resource_type="PayrollRun",
        resource_id=str(run.pk), action_label="pay_payroll_obligation",
    )
    if run.status != PayrollRun.STATUS_POSTED:
        raise ValidationError("فقط لیست ثبت‌شده قابل پرداخت است.")
    if financial_account.business_id != run.business_id or not financial_account.is_active:
        raise ValidationError("حساب مالی معتبر این کسب‌وکار نیست.")
    remaining = run_remaining(run, kind)
    amount = remaining if amount_rial is None else amount_rial
    if amount <= 0 or amount > remaining:
        raise ValidationError("مبلغ پرداخت از ماندهٔ پرداختنی بیشتر است یا صفر است.")
    acquire_posting_locks(business_id=run.business_id)
    payment = PayrollPayment.objects.create(
        run=run, kind=kind, financial_account=financial_account, amount_rial=amount,
        effective_date=effective_date, created_by=actor,
    )
    is_cash = financial_account.account_type == FinancialAccount.TYPE_CASH
    gl_code = "1101" if is_cash else "1102"
    dim_type = Account.DIM_CASH_ACCOUNT if is_cash else Account.DIM_BANK_ACCOUNT
    CashMovement.objects.create(
        business=run.business, financial_account=financial_account,
        bucket=CashMovement.BUCKET_SETTLED, effective_date=effective_date,
        direction=CashMovement.DIR_OUT, amount_rial=amount,
        method=CashMovement.METHOD_CASH if is_cash else CashMovement.METHOD_BANK_TRANSFER,
        source_type="payroll_payment", source_id=payment.pk, source_line_id=1,
    )
    label = dict(PayrollPayment.KIND_CHOICES)[kind]
    entry = post_journal_entry(
        business=run.business, effective_date=effective_date,
        description=f"{label} — لیست {run.year}/{run.month}",
        lines=[
            JournalLineInput(PAYABLE_BY_KIND[kind], debit=amount, description=label, rule_code=RULE_CODE),
            JournalLineInput(gl_code, credit=amount, description=label,
                             dimension_type=dim_type, dimension_id=financial_account.pk,
                             rule_code=RULE_CODE),
        ],
        actor=actor, source_type="payroll_payment", source_id=payment.pk,
        rule_code=RULE_CODE, is_manual=False,
        idempotency_key=f"payroll-payment-{payment.pk}",
    )
    payment.journal_entry = entry
    payment.save(update_fields=["journal_entry"])
    return payment


@transaction.atomic
def reverse_payment(*, payment: PayrollPayment, actor: User,
                    effective_date: datetime.date, reason: str) -> JournalEntry:
    from apps.treasury.models import CashMovement

    require_business_permission(
        actor, payment.run.business, PERM_PAYROLL, resource_type="PayrollPayment",
        resource_id=str(payment.pk), action_label="reverse_payroll_payment",
    )
    if payment.status != PayrollPayment.STATUS_POSTED or payment.journal_entry_id is None:
        raise ValidationError("فقط پرداخت ثبت‌شده قابل برگشت است.")
    acquire_posting_locks(business_id=payment.run.business_id)
    reversal = reverse_journal_entry(
        entry=payment.journal_entry, effective_date=effective_date, reason=reason,
        actor=actor, _domain_call=True,
    )
    CashMovement.objects.create(
        business=payment.run.business, financial_account=payment.financial_account,
        bucket=CashMovement.BUCKET_SETTLED, effective_date=effective_date,
        direction=CashMovement.DIR_IN, amount_rial=payment.amount_rial,
        method=CashMovement.METHOD_OTHER, source_type="payroll_payment_reversal",
        source_id=payment.pk, source_line_id=1,
    )
    payment.status = PayrollPayment.STATUS_REVERSED
    payment.save(update_fields=["status"])
    return reversal


@transaction.atomic
def link_production_labor(*, production_order, payslip: Payslip, actor: User,
                          amount_rial: int, note: str = "") -> ProductionLaborLink:
    """Link manual production labour to a payslip; blocks over-linking."""
    require_business_permission(
        actor, payslip.run.business, PERM_PAYROLL, resource_type="ProductionLaborLink",
        action_label="link_production_labor",
    )
    if production_order.business_id != payslip.run.business_id:
        raise ValidationError("کارت تولید و فیش از یک کسب‌وکار نیستند.")
    if amount_rial <= 0:
        raise ValidationError("مبلغ پیوند باید مثبت باشد.")
    linked_order = int(production_order.payroll_labor_links.aggregate(
        t=Sum("amount_rial"))["t"] or 0)
    if linked_order + amount_rial > production_order.labor_rial:
        raise ValidationError("جمع پیوند از دستمزد دستی کارت تولید بیشتر می‌شود.")
    linked_slip = int(payslip.production_labor_links.aggregate(
        t=Sum("amount_rial"))["t"] or 0)
    if linked_slip + amount_rial > payslip.gross_rial:
        raise ValidationError("جمع پیوند از ناخالص فیش بیشتر می‌شود.")
    return ProductionLaborLink.objects.create(
        production_order=production_order, payslip=payslip,
        amount_rial=amount_rial, note=note, created_by=actor,
    )


def production_labor_warning(production_order) -> str:
    """Double-count warning when manual labour has no payroll link."""
    if not production_order.labor_rial:
        return ""
    linked = int(production_order.payroll_labor_links.aggregate(
        t=Sum("amount_rial"))["t"] or 0)
    if linked >= production_order.labor_rial:
        return ""
    return ("دستمزد دستی این کارت تولید به فیش حقوق پیوند نخورده است؛ "
            "اگر همان دستمزد در لیست حقوق هم آمده باشد دوباره شمرده می‌شود.")

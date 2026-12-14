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
    ("61", "6111", "سنوات پایان کار", Account.BALANCE_DEBIT),
    ("21", "2111", "ذخیرهٔ سنوات پایان کار", Account.BALANCE_CREDIT),
    ("61", "6112", "بازخرید مرخصی", Account.BALANCE_DEBIT),
)


def _round(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _prorate(monthly: int, days_worked: int, days_in_month: int) -> int:
    return _round(Decimal(monthly) * days_worked / days_in_month)


def _percent(amount: int, percent: int) -> int:
    return _round(Decimal(amount) * percent / 100)


DEFAULTS_YEAR = 1405  # the model defaults and DEFAULT_TAX_BRACKETS are the verified 1405 figures


def get_or_create_parameter(business: Business, year: int, *, allow_defaults: bool = False) -> PayrollParameter:
    """The year's statutory parameters.

    Review 2026-12-13: a missing year used to be created silently with the
    1405 wage, allowances and tax brackets. Now only 1405 is created from the
    defaults automatically; another year must first be saved on the
    parameters page (allow_defaults=True there: the user sees and edits it).
    """
    if (
        not allow_defaults
        and year != DEFAULTS_YEAR
        and not PayrollParameter.objects.filter(business=business, year=year).exists()
    ):
        raise ValidationError(
            f"پارامترهای حقوق سال {year} (حداقل مزد، مزایا و پلکان مالیات) هنوز ثبت نشده است؛ "
            "اول از «پارامترهای حقوق» عددهای مصوب همان سال را ثبت کنید."
        )
    param, _ = PayrollParameter.objects.get_or_create(
        business=business, year=year, defaults={"tax_brackets": DEFAULT_TAX_BRACKETS}
    )
    if not param.tax_brackets:
        param.tax_brackets = DEFAULT_TAX_BRACKETS
        param.save(update_fields=["tax_brackets"])
    return param


def eid_excess_tax(excess: int, brackets: list) -> int:
    """Tax on the Eid amount above its own exemption.

    Review 2026-12-13: the excess was put through the full salary brackets,
    whose first (zero-rate) band is the same 400,000,000 exemption again, so
    Eid up to about twice the exemption paid no tax. The exemption is applied
    once: the excess is taxed from the first non-zero band upward.
    """
    if excess <= 0:
        return 0
    zero_top = 0
    for upper, rate in brackets:
        if int(rate) == 0 and upper is not None:
            zero_top = int(upper)
        else:
            break
    return tax_for(zero_top + excess, brackets) - tax_for(zero_top, brackets)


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


def shift_percent(param: PayrollParameter, shift_type: str) -> Decimal:
    """Shift premium percent of base wage (arts. 55/56, digest 3.1.2)."""
    percents = {
        Payslip.SHIFT_NONE: Decimal(0),
        Payslip.SHIFT_MORNING_EVENING: param.shift_morning_evening_percent,
        Payslip.SHIFT_MORNING_EVENING_NIGHT: param.shift_morning_evening_night_percent,
        Payslip.SHIFT_DAY_NIGHT: param.shift_day_night_percent,
    }
    if shift_type not in percents:
        raise ValidationError("نوع نوبت‌کاری نامعتبر است.")
    return Decimal(percents[shift_type])


def _monthly_base_wage(employee: Employee, param: PayrollParameter) -> int:
    if employee.wage_type == Employee.WAGE_LABOUR:
        return param.min_daily_wage_rial * 30
    return employee.agreed_monthly_rial


def severance_monthly_base(employee: Employee, param: PayrollParameter) -> int:
    """«آخرین حقوق» base for severance; whether fixed allowances count is
    not established in the sources, so it is an explicit parameter."""
    base = _monthly_base_wage(employee, param)
    if param.severance_includes_fixed_allowances:
        if employee.wage_type == Employee.WAGE_LABOUR:
            base += param.housing_monthly_rial + param.bon_monthly_rial
            if employee.is_married:
                base += param.married_monthly_rial
            if employee.seniority_eligible:
                base += param.seniority_monthly_rial
        base += employee.extra_allowances_monthly_rial
    return base


def severance_amount(employee: Employee, param: PayrollParameter, *,
                     years_milli: int) -> int:
    """End-of-service severance: severance_days_per_year of daily base wage
    per year of service, pro-rated (arts. 24/31, digest 3.1.5)."""
    if years_milli < 0:
        raise ValidationError("سابقهٔ سنوات نمی‌تواند منفی باشد.")
    if param.severance_requires_one_year and years_milli < 1000:
        return 0
    daily = Decimal(severance_monthly_base(employee, param)) / 30
    return _round(daily * param.severance_days_per_year * Decimal(years_milli) / 1000)


def leave_balance_days_milli(employee: Employee) -> int:
    """Unused paid-leave balance: opening + accrual from posted monthly
    runs − paid leave taken in posted runs − posted buyouts. Reversed runs
    drop out automatically; nothing is mutated on the employee."""
    monthly = Payslip.objects.filter(
        employee=employee, run__kind=PayrollRun.KIND_MONTHLY,
        run__status=PayrollRun.STATUS_POSTED,
    ).aggregate(accrual=Sum("leave_accrual_days_milli"), taken=Sum("paid_leave_days"))
    bought = Payslip.objects.filter(
        employee=employee, run__kind=PayrollRun.KIND_LEAVE_BUYOUT,
        run__status=PayrollRun.STATUS_POSTED,
    ).aggregate(t=Sum("leave_buyout_days_milli"))["t"] or 0
    return (employee.opening_leave_balance_days_milli
            + int(monthly["accrual"] or 0)
            - int(monthly["taken"] or 0) * 1000
            - int(bought))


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
    shift_type: str = Payslip.SHIFT_NONE,
) -> dict:
    if days_worked < 0 or days_worked > days_in_month:
        raise ValidationError("روزهای کارکرد نمی‌تواند بیشتر از روزهای ماه باشد.")
    if min(overtime_hours_milli, night_hours_milli, holiday_days,
           paid_leave_days, sick_leave_days, unpaid_leave_days) < 0:
        raise ValidationError("کارکرد و مرخصی نمی‌تواند منفی باشد.")
    if days_worked + paid_leave_days + sick_leave_days + unpaid_leave_days > days_in_month:
        raise ValidationError("جمع کارکرد و مرخصی‌ها از روزهای ماه بیشتر است.")
    percent_shift = shift_percent(param, shift_type)
    if shift_type != Payslip.SHIFT_NONE and night_hours_milli:
        # The 35% night premium is for non-shift workers only (art. 58);
        # shift workers get the shift premium instead (digest 3.1.2).
        raise ValidationError("شب‌کاری ۳۵٪ برای کارگر نوبتی اضافه نمی‌شود؛ نوبت‌کاری را ثبت کنید.")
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
    # Shift premium: percent of base wage, pro-rated by paid days;
    # insurable and taxable like the other premiums (digest 3.2.2).
    shift = _round(Decimal(monthly_wage) * percent_shift / 100
                   * paid_days / days_in_month) if paid_days else 0
    gross = (base + seniority + housing + bon + consumable + married + child + extra
             + overtime + night + holiday + shift)
    eid_accrual = _round(Decimal(eid_annual_amount(employee, param)) / 12
                         * paid_days / days_in_month) if paid_days else 0
    # Monthly severance reserve: one twelfth of a year's entitlement.
    severance_accrual = _round(
        Decimal(severance_amount(employee, param, years_milli=1000)) / 12
        * paid_days / days_in_month
    ) if paid_days else 0
    # Paid-leave accrual: annual entitlement spread over twelve months.
    leave_accrual_milli = _round(
        Decimal(param.annual_paid_leave_days * 1000) / 12 * paid_days / days_in_month
    ) if paid_days else 0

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
        "shift_type": shift_type,
        "shift_rial": shift,
        "severance_accrual_rial": severance_accrual,
        "leave_accrual_days_milli": leave_accrual_milli,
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
    # Review 2026-12-14 (M-H21): rebuild under a row lock so a parallel
    # post or rebuild of the same list waits instead of racing.
    existing = (
        PayrollRun.objects.select_for_update()
        .filter(business=business, year=year, month=month, kind=PayrollRun.KIND_MONTHLY)
        .exclude(status=PayrollRun.STATUS_REVERSED)
        .order_by("pk")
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
    if not days_map and not attendance:
        # Phase 17: confirmed work-management attendance of this Jalali
        # month feeds the automatic list once (assignments keep their
        # payroll link, so rebuilding never double-counts). Manual
        # attendance rebuilds stay manual and are not overridden.
        if getattr(business, "work_management_enabled", False):
            from apps.workmgmt.services import apply_confirmed_work_to_run

            apply_confirmed_work_to_run(run)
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
        severance_accrual=Sum("severance_accrual_rial"),
        severance=Sum("severance_rial"),
        leave_buyout=Sum("leave_buyout_rial"),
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
    acquire_posting_locks(business_id=run.business_id)
    # Review 2026-12-14 (M-H21): re-read the list under its row lock.
    PayrollRun.objects.select_for_update().filter(pk=run.pk).first()
    run.refresh_from_db()
    if run.status != PayrollRun.STATUS_DRAFT:
        raise ValidationError("فقط لیست پیش‌نویس قابل ثبت قطعی است.")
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
    if run.kind in (PayrollRun.KIND_SEVERANCE, PayrollRun.KIND_LEAVE_BUYOUT):
        return _post_settlement_run(run, actor, totals, employer_share, insurance_total)
    lines = [
        JournalLineInput("6101", debit=totals["gross"], description="حقوق و دستمزد ماهانه", rule_code=RULE_CODE),
        JournalLineInput("6110", debit=totals["eid_accrual"], description="ذخیرهٔ ماهانهٔ عیدی", rule_code=RULE_CODE),
        JournalLineInput("2110", credit=totals["eid_accrual"], description="ذخیرهٔ عیدی پرداختنی", rule_code=RULE_CODE),
        JournalLineInput("6111", debit=totals["severance_accrual"], description="ذخیرهٔ ماهانهٔ سنوات پایان کار", rule_code=RULE_CODE),
        JournalLineInput("2111", credit=totals["severance_accrual"], description="ذخیرهٔ سنوات پایان کار", rule_code=RULE_CODE),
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


def _post_settlement_run(run, actor, totals, employer_share, insurance_total):
    """Severance / leave-buyout settlement posting. Severance draws the
    monthly reserve (2111) first and expenses the rest (6111); leave
    buyout is expensed in full (6112) — no money reserve is kept for it."""
    if run.kind == PayrollRun.KIND_SEVERANCE:
        amount = totals["severance"]
        accrued = int(Payslip.objects.filter(
            run__business=run.business, run__kind=PayrollRun.KIND_MONTHLY,
            run__status=PayrollRun.STATUS_POSTED,
        ).aggregate(t=Sum("severance_accrual_rial"))["t"] or 0)
        already_paid = int(Payslip.objects.filter(
            run__business=run.business, run__kind=PayrollRun.KIND_SEVERANCE,
            run__status=PayrollRun.STATUS_POSTED,
        ).aggregate(t=Sum("severance_rial"))["t"] or 0)
        reserve_draw = max(min(accrued - already_paid, amount), 0)
        debit_lines = [
            JournalLineInput("2111", debit=reserve_draw, description="برداشت از ذخیرهٔ سنوات", rule_code=RULE_CODE),
            JournalLineInput("6111", debit=amount - reserve_draw, description="سنوات پایان کار", rule_code=RULE_CODE),
        ]
        description = f"تسویهٔ سنوات پایان کار {run.year}/{run.month}"
    else:
        amount = totals["leave_buyout"]
        debit_lines = [
            JournalLineInput("6112", debit=amount, description="بازخرید مرخصی استفاده‌نشده", rule_code=RULE_CODE),
        ]
        description = f"بازخرید مرخصی {run.year}/{run.month}"
    lines = debit_lines + [
        JournalLineInput("6109", debit=employer_share, description="بیمهٔ سهم کارفرما", rule_code=RULE_CODE),
        JournalLineInput("2107", credit=totals["net"], description="خالص پرداختنی", rule_code=RULE_CODE),
        JournalLineInput("2108", credit=insurance_total, description="حق بیمهٔ پرداختنی", rule_code=RULE_CODE),
        JournalLineInput("2109", credit=totals["tax"], description="مالیات پرداختنی", rule_code=RULE_CODE),
        JournalLineInput("2102", credit=totals["other"], description="سایر کسور", rule_code=RULE_CODE),
    ]
    lines = [line for line in lines if line.debit or line.credit]
    entry = post_journal_entry(
        business=run.business, effective_date=run.effective_date,
        description=description, lines=lines, actor=actor,
        source_type="payroll_run", source_id=run.pk, rule_code=RULE_CODE,
        is_manual=False, idempotency_key=f"payroll-run-{run.pk}",
    )
    run.status = PayrollRun.STATUS_POSTED
    run.journal_entry = entry
    run.posted_at = timezone.now()
    run.save(update_fields=["status", "journal_entry", "posted_at"])
    return entry


def _settlement_slip(employee, param, amount, *, tax_exempt, insurable, **fields):
    insurance_base = amount if (employee.is_insured and insurable) else 0
    emp_ins = _percent(insurance_base, param.employee_insurance_percent)
    er_ins = unemp = 0
    if insurance_base and not param.employer_insurance_exempt:
        er_ins = _percent(insurance_base, param.employer_insurance_percent)
        unemp = _percent(insurance_base, param.unemployment_percent)
    tax_base = 0 if tax_exempt else max(amount - emp_ins, 0)
    tax = tax_for(tax_base, param.tax_brackets or DEFAULT_TAX_BRACKETS) \
        if (tax_base and employee.tax_applies) else 0
    return Payslip(
        employee=employee, days_worked=0, gross_rial=amount,
        insurance_base_rial=insurance_base, employee_insurance_rial=emp_ins,
        employer_insurance_rial=er_ins, unemployment_rial=unemp,
        tax_base_rial=tax_base, tax_rial=tax, net_rial=amount - emp_ins - tax,
        **fields,
    )


def _build_settlement_run(*, business, actor, kind, year, month, effective_date,
                          slips_by_employee):
    existing = (PayrollRun.objects.select_for_update()
                .filter(business=business, year=year, month=month, kind=kind)
                .exclude(status=PayrollRun.STATUS_REVERSED).order_by("pk").first())
    if existing and existing.status == PayrollRun.STATUS_POSTED:
        raise ValidationError("لیست تسویهٔ این ماه ثبت قطعی شده است.")
    param = get_or_create_parameter(business, year)
    run = existing or PayrollRun(business=business, parameter=param, year=year,
                                 month=month, kind=kind, created_by=actor)
    run.parameter = param
    run.days_in_month = 30
    run.effective_date = effective_date
    run.status = PayrollRun.STATUS_DRAFT
    run.save()
    run.payslips.all().delete()
    slips = slips_by_employee(param)
    for slip in slips:
        slip.run = run
    Payslip.objects.bulk_create(slips)
    return run


@transaction.atomic
def build_severance_run(*, business: Business, actor: User, year: int, month: int,
                        effective_date: datetime.date,
                        years_milli_by_employee: dict[int, int]) -> PayrollRun:
    """End-of-service severance settlement for the named employees."""
    require_business_permission(
        actor, business, PERM_PAYROLL, resource_type="PayrollRun",
        action_label="build_severance_run",
    )
    if not years_milli_by_employee:
        raise ValidationError("برای تسویهٔ سنوات دست‌کم یک کارمند با سابقه لازم است.")

    def slips(param):
        result = []
        for employee_id, years_milli in years_milli_by_employee.items():
            employee = Employee.objects.filter(business=business, pk=employee_id).first()
            if employee is None:
                raise ValidationError("کارمند تسویه در این کسب‌وکار نیست.")
            amount = severance_amount(employee, param, years_milli=years_milli)
            result.append(_settlement_slip(
                employee, param, amount,
                tax_exempt=param.severance_tax_exempt,
                insurable=param.severance_insurable,
                severance_years_milli=years_milli, severance_rial=amount,
            ))
        return result

    return _build_settlement_run(
        business=business, actor=actor, kind=PayrollRun.KIND_SEVERANCE,
        year=year, month=month, effective_date=effective_date, slips_by_employee=slips,
    )


@transaction.atomic
def build_leave_buyout_run(*, business: Business, actor: User, year: int, month: int,
                           effective_date: datetime.date,
                           days_milli_by_employee: dict[int, int]) -> PayrollRun:
    """Buyout of unused paid leave (art. 71): balance × daily wage, capped
    at the employee's actual leave balance."""
    require_business_permission(
        actor, business, PERM_PAYROLL, resource_type="PayrollRun",
        action_label="build_leave_buyout_run",
    )
    if not days_milli_by_employee:
        raise ValidationError("برای بازخرید مرخصی دست‌کم یک کارمند لازم است.")

    def slips(param):
        result = []
        for employee_id, days_milli in days_milli_by_employee.items():
            employee = Employee.objects.filter(business=business, pk=employee_id).first()
            if employee is None:
                raise ValidationError("کارمند بازخرید در این کسب‌وکار نیست.")
            if days_milli <= 0:
                raise ValidationError("روزهای بازخرید باید مثبت باشد.")
            if days_milli > leave_balance_days_milli(employee):
                raise ValidationError(
                    f"بازخرید از ماندهٔ مرخصی {employee.full_name} بیشتر است.")
            amount = _round(Decimal(_daily_wage(employee, param))
                            * Decimal(days_milli) / 1000)
            result.append(_settlement_slip(
                employee, param, amount,
                tax_exempt=param.leave_buyout_tax_exempt,
                insurable=param.leave_buyout_insurable,
                leave_buyout_days_milli=days_milli, leave_buyout_rial=amount,
            ))
        return result

    return _build_settlement_run(
        business=business, actor=actor, kind=PayrollRun.KIND_LEAVE_BUYOUT,
        year=year, month=month, effective_date=effective_date, slips_by_employee=slips,
    )


@transaction.atomic
def reverse_run(*, run: PayrollRun, actor: User, effective_date: datetime.date, reason: str) -> JournalEntry:
    require_business_permission(
        actor, run.business, PERM_PAYROLL, resource_type="PayrollRun",
        resource_id=str(run.pk), action_label="reverse_payroll_run",
    )
    acquire_posting_locks(business_id=run.business_id)
    PayrollRun.objects.select_for_update().filter(pk=run.pk).first()
    run.refresh_from_db()
    if run.status != PayrollRun.STATUS_POSTED or run.journal_entry_id is None:
        raise ValidationError("فقط لیست ثبت‌شده قابل برگشت است.")
    if run.payments.filter(status=PayrollPayment.STATUS_POSTED).exists():
        raise ValidationError("اول پرداخت‌های این لیست را برگشت بزنید.")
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
    existing = (PayrollRun.objects.select_for_update()
                .filter(business=business, year=year, month=12, kind=PayrollRun.KIND_EID)
                .exclude(status=PayrollRun.STATUS_REVERSED).order_by("pk").first())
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
        tax = eid_excess_tax(tax_base, param.tax_brackets or DEFAULT_TAX_BRACKETS) if employee.tax_applies else 0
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
                       effective_date: datetime.date, amount_rial: int | None = None,
                       confirm_warnings: bool = False) -> PayrollPayment:
    """Pay net/insurance/tax from treasury, closing 2107/2108/2109.

    Review 2026-12-13: the same guards as any other treasury payment —
    the member's allowed accounts, a row lock on the cash/bank account,
    the payable re-read under that lock, and the negative-balance policy.
    """
    from apps.core.member_limits import check_financial_account_allowed
    from apps.core.types import format_jalali
    from apps.treasury.models import CashMovement, FinancialAccount
    from apps.treasury.services import check_cash_outflow_balance

    require_business_permission(
        actor, run.business, PERM_PAYROLL, resource_type="PayrollRun",
        resource_id=str(run.pk), action_label="pay_payroll_obligation",
    )
    if run.status != PayrollRun.STATUS_POSTED:
        raise ValidationError("فقط لیست ثبت‌شده قابل پرداخت است.")
    if financial_account.business_id != run.business_id or not financial_account.is_active:
        raise ValidationError("حساب مالی معتبر این کسب‌وکار نیست.")
    check_financial_account_allowed(actor, run.business, financial_account)
    acquire_posting_locks(business_id=run.business_id, financial_account_ids=[financial_account.pk])
    financial_account.refresh_from_db()
    # Review 2026-12-14 (Gemini G-2): same order as post_run/reverse_run —
    # posting locks first, then the list row; re-check its status under it.
    PayrollRun.objects.select_for_update().filter(pk=run.pk).first()
    run.refresh_from_db()
    if run.status != PayrollRun.STATUS_POSTED:
        raise ValidationError("این لیست همین حالا برگشت خورد و دیگر قابل پرداخت نیست.")
    remaining = run_remaining(run, kind)  # read under the lock: two payments cannot both pass
    amount = remaining if amount_rial is None else amount_rial
    if amount <= 0 or amount > remaining:
        raise ValidationError("مبلغ پرداخت از ماندهٔ پرداختنی بیشتر است یا صفر است.")
    chk = check_cash_outflow_balance(
        financial_account=financial_account, bucket=CashMovement.BUCKET_SETTLED,
        effective_date=effective_date, outbound_amount=amount,
    )
    if chk["would_go_negative"]:
        msg = (
            f"ماندهٔ «{financial_account.name}» در تاریخ {format_jalali(chk['first_negative_date'])} منفی می‌شود "
            f"(حداقل مانده: {chk['min_eod_before']}، مبلغ پرداخت: {amount})."
        )
        if financial_account.negative_balance_policy == FinancialAccount.NEG_BLOCK:
            raise ValidationError(msg)
        if not confirm_warnings:
            raise ValidationError(f"{msg} برای ثبت با ماندهٔ منفی، تأیید لازم است.")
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
    acquire_posting_locks(business_id=payment.run.business_id,
                          financial_account_ids=[payment.financial_account_id])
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

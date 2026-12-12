"""Phase 12: shift work, end-of-service severance, leave buyout."""

import datetime
from decimal import ROUND_HALF_UP, Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db.models import Sum

from apps.ledger.models import JournalLine
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.payroll.models import Employee, Payslip
from apps.payroll.services import (
    build_leave_buyout_run,
    build_run,
    build_severance_run,
    calculate_payslip,
    get_or_create_parameter,
    leave_balance_days_milli,
    post_run,
    reverse_run,
    severance_amount,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def payroll_business(business, manager_user):
    seed_default_coa(business)
    create_fiscal_year(
        business=business, actor=manager_user, name="۱۴۰۵",
        start_date=datetime.date(2026, 3, 21), end_date=datetime.date(2027, 3, 20),
    )
    return business


def _employee(business, **kw):
    defaults = dict(first_name="علی", last_name="کارگر")
    defaults.update(kw)
    return Employee.objects.create(business=business, **defaults)


def _round(v):
    return int(Decimal(v).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _balance(business, code):
    agg = JournalLine.objects.filter(
        journal_entry__business=business, account__code=code
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    return int(agg["d"] or 0) - int(agg["c"] or 0)


def test_shift_premiums_insurable_taxable_and_no_night_stacking(payroll_business):
    param = get_or_create_parameter(payroll_business, 1405)
    emp = _employee(payroll_business)
    monthly = param.min_daily_wage_rial * 30
    for shift_type, percent in (
        (Payslip.SHIFT_MORNING_EVENING, Decimal("10")),
        (Payslip.SHIFT_MORNING_EVENING_NIGHT, Decimal("15")),
        (Payslip.SHIFT_DAY_NIGHT, Decimal("22.5")),
    ):
        slip = calculate_payslip(emp, param, days_worked=30, days_in_month=30,
                                 shift_type=shift_type)
        assert slip["shift_rial"] == _round(Decimal(monthly) * percent / 100)
        # Insurable: shift premium is inside the insurance base.
        assert slip["insurance_base_rial"] == slip["gross_rial"]
        assert slip["shift_type"] == shift_type
    # Half month pro-rates the premium.
    slip = calculate_payslip(emp, param, days_worked=15, days_in_month=30,
                             shift_type=Payslip.SHIFT_MORNING_EVENING)
    assert slip["shift_rial"] == _round(Decimal(monthly) * Decimal("0.10") / 2)
    # 35% night premium does not stack on shift work (art. 58 vs 55/56).
    with pytest.raises(ValidationError):
        calculate_payslip(emp, param, days_worked=30, days_in_month=30,
                          shift_type=Payslip.SHIFT_DAY_NIGHT, night_hours_milli=8_000)
    with pytest.raises(ValidationError):
        calculate_payslip(emp, param, days_worked=30, days_in_month=30,
                          shift_type="bogus")


def test_severance_amount_and_monthly_reserve(payroll_business, manager_user):
    param = get_or_create_parameter(payroll_business, 1405)
    emp = _employee(payroll_business)
    # One month of base wage per year; 2.5 years pro-rated.
    assert severance_amount(emp, param, years_milli=1000) == param.min_daily_wage_rial * 30
    assert severance_amount(emp, param, years_milli=2500) == _round(
        Decimal(param.min_daily_wage_rial * 30) * Decimal("2.5"))
    # Agreed wage base.
    agreed = _employee(payroll_business, first_name="رضا",
                       wage_type=Employee.WAGE_AGREED, agreed_monthly_rial=200_000_000)
    assert severance_amount(agreed, param, years_milli=3000) == 600_000_000
    # Monthly run accrues one twelfth and posts the reserve balanced.
    run = build_run(business=payroll_business, actor=manager_user, year=1405, month=9,
                    days_in_month=30, effective_date=datetime.date(2026, 12, 21),
                    attendance_by_employee={
                        emp.pk: {"days_worked": 30,
                                 "shift_type": Payslip.SHIFT_MORNING_EVENING_NIGHT},
                        agreed.pk: {"days_worked": 30},
                    })
    post_run(run=run, actor=manager_user)
    slip = run.payslips.get(employee=emp)
    assert slip.shift_rial > 0
    assert slip.severance_accrual_rial == _round(
        Decimal(param.min_daily_wage_rial * 30) / 12)
    total_accrual = sum(s.severance_accrual_rial for s in run.payslips.all())
    assert _balance(payroll_business, "2111") == -total_accrual
    assert _balance(payroll_business, "6111") == total_accrual


def test_severance_settlement_draws_reserve_tax_insurance_exempt(
        payroll_business, manager_user):
    emp = _employee(payroll_business)
    run = build_run(business=payroll_business, actor=manager_user, year=1405, month=9,
                    days_in_month=30, effective_date=datetime.date(2026, 12, 21))
    post_run(run=run, actor=manager_user)
    accrued = run.payslips.get().severance_accrual_rial
    settle = build_severance_run(
        business=payroll_business, actor=manager_user, year=1405, month=10,
        effective_date=datetime.date(2027, 1, 20),
        years_milli_by_employee={emp.pk: 2000},
    )
    slip = settle.payslips.get()
    assert slip.severance_rial == 5_541_850 * 60
    # Art. 91(5): tax exempt; not insurable by default.
    assert slip.tax_rial == 0
    assert slip.employee_insurance_rial == 0
    assert slip.net_rial == slip.severance_rial
    post_run(run=settle, actor=manager_user)
    lines = {line.account.code: (line.debit, line.credit)
             for line in settle.journal_entry.lines.all()}
    assert lines["2111"][0] == accrued
    assert lines["6111"][0] == slip.severance_rial - accrued
    assert lines["2107"][1] == slip.net_rial
    assert _balance(payroll_business, "2111") == 0
    # Reversal restores the reserve.
    reverse_run(run=settle, actor=manager_user,
                effective_date=datetime.date(2027, 1, 21), reason="تست")
    assert _balance(payroll_business, "2111") == -accrued


def test_leave_balance_accrual_taken_and_buyout(payroll_business, manager_user):
    emp = _employee(payroll_business, opening_leave_balance_days_milli=5_000)
    assert leave_balance_days_milli(emp) == 5_000
    run = build_run(business=payroll_business, actor=manager_user, year=1405, month=9,
                    days_in_month=30, effective_date=datetime.date(2026, 12, 21),
                    attendance_by_employee={emp.pk: {"days_worked": 28,
                                                     "paid_leave_days": 2}})
    post_run(run=run, actor=manager_user)
    # Accrual 26/12 days minus 2 taken, on top of the 5-day opening.
    accrual = run.payslips.get().leave_accrual_days_milli
    assert accrual == _round(Decimal(26_000) / 12)
    assert leave_balance_days_milli(emp) == 5_000 + accrual - 2_000
    # Buyout beyond the balance is blocked.
    with pytest.raises(ValidationError):
        build_leave_buyout_run(
            business=payroll_business, actor=manager_user, year=1405, month=10,
            effective_date=datetime.date(2027, 1, 20),
            days_milli_by_employee={emp.pk: 99_000},
        )
    buyout = build_leave_buyout_run(
        business=payroll_business, actor=manager_user, year=1405, month=10,
        effective_date=datetime.date(2027, 1, 20),
        days_milli_by_employee={emp.pk: 4_000},
    )
    slip = buyout.payslips.get()
    assert slip.leave_buyout_rial == 4 * 5_541_850
    assert slip.tax_rial == 0
    assert slip.employee_insurance_rial == 0
    assert slip.net_rial == slip.leave_buyout_rial
    post_run(run=buyout, actor=manager_user)
    lines = {line.account.code: (line.debit, line.credit)
             for line in buyout.journal_entry.lines.all()}
    assert lines["6112"][0] == slip.leave_buyout_rial
    assert lines["2107"][1] == slip.net_rial
    assert leave_balance_days_milli(emp) == 5_000 + accrual - 2_000 - 4_000
    # Reversal restores the balance.
    reverse_run(run=buyout, actor=manager_user,
                effective_date=datetime.date(2027, 1, 21), reason="تست")
    assert leave_balance_days_milli(emp) == 5_000 + accrual - 2_000


def test_payroll_pages_render(payroll_business, manager_user, client):
    emp = _employee(payroll_business, opening_leave_balance_days_milli=3_000)
    run = build_run(business=payroll_business, actor=manager_user, year=1405, month=9,
                    days_in_month=30, effective_date=datetime.date(2026, 12, 21))
    client.force_login(manager_user)
    session = client.session
    session["business_id"] = payroll_business.pk
    session.save()
    for url in ("/payroll/", f"/payroll/runs/{run.pk}/", "/payroll/employees/",
                "/payroll/parameters/"):
        response = client.get(url)
        assert response.status_code == 200, url
    assert emp.full_name.encode() in client.get("/payroll/employees/").content

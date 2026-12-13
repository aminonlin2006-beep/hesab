"""Phase 10 payroll completion: Eid, premiums, leave, treasury payments, labour link."""

import datetime
from decimal import ROUND_HALF_UP, Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db.models import Sum

from apps.ledger.models import JournalLine
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.payroll.models import Employee, PayrollPayment
from apps.payroll.services import (
    build_eid_run,
    build_run,
    calculate_payslip,
    eid_annual_amount,
    get_or_create_parameter,
    link_production_labor,
    pay_run_obligation,
    post_run,
    production_labor_warning,
    reverse_payment,
    reverse_run,
    run_remaining,
)
from apps.treasury.models import CashMovement, FinancialAccount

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


def test_premiums_and_leave_effects(payroll_business):
    param = get_or_create_parameter(payroll_business, 1405)
    emp = _employee(payroll_business)
    # 24 worked + 2 paid leave + 2 sick (unpaid by default) + 2 unpaid = 30.
    slip = calculate_payslip(
        emp, param, days_worked=24, days_in_month=30,
        overtime_hours_milli=10_000, night_hours_milli=8_000, holiday_days=1,
        paid_leave_days=2, sick_leave_days=2, unpaid_leave_days=2,
    )
    hourly = Decimal(param.min_daily_wage_rial * 30) / 220
    assert slip["overtime_rial"] == _round(hourly * Decimal("1.4") * 10)
    assert slip["night_rial"] == _round(hourly * Decimal("0.35") * 8)
    assert slip["holiday_rial"] == _round(Decimal(param.min_daily_wage_rial) * Decimal("0.4"))
    # Base paid for 26 days (worked + paid leave); sick/unpaid not paid.
    assert slip["base_wage_rial"] == param.min_daily_wage_rial * 26
    # Premiums are insurable: base includes them (above floor, below cap).
    assert slip["insurance_base_rial"] == slip["gross_rial"]
    assert slip["eid_accrual_rial"] > 0
    with pytest.raises(ValidationError):
        calculate_payslip(emp, param, days_worked=29, days_in_month=30, paid_leave_days=2)


def test_eid_amount_cap_and_proration(payroll_business):
    param = get_or_create_parameter(payroll_business, 1405)
    minimum = _employee(payroll_business)
    # 60 days of minimum wage, below the 90-day cap.
    assert eid_annual_amount(minimum, param) == 60 * 5_541_850
    assert eid_annual_amount(minimum, param, months_worked=6) == 30 * 5_541_850
    high = _employee(payroll_business, first_name="رضا", wage_type=Employee.WAGE_AGREED,
                     agreed_monthly_rial=300_000_000)
    # Digest example: 2x monthly would be 600M, cap 90x minimum applies.
    assert eid_annual_amount(high, param) == 498_766_500


def _posted_monthly(business, manager_user):
    _employee(business)
    run = build_run(business=business, actor=manager_user, year=1405, month=9,
                    days_in_month=30, effective_date=datetime.date(2026, 12, 21))
    post_run(run=run, actor=manager_user)
    return run


def _balance(business, code):
    agg = JournalLine.objects.filter(
        journal_entry__business=business, account__code=code
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    return int(agg["d"] or 0) - int(agg["c"] or 0)


def test_monthly_accrual_then_eid_run_draws_reserve(payroll_business, manager_user):
    run = _posted_monthly(payroll_business, manager_user)
    slip = run.payslips.get()
    assert slip.eid_accrual_rial == _round(Decimal(60 * 5_541_850) / 12)
    assert _balance(payroll_business, "2110") == -slip.eid_accrual_rial
    eid_run = build_eid_run(business=payroll_business, actor=manager_user, year=1405,
                            effective_date=datetime.date(2027, 3, 15))
    eid_slip = eid_run.payslips.get()
    assert eid_slip.eid_rial == 60 * 5_541_850
    # Tax exempt up to 400M parameter: 332.5M fully exempt; insurance zero.
    assert eid_slip.tax_rial == 0
    assert eid_slip.employee_insurance_rial == 0
    assert eid_slip.net_rial == eid_slip.eid_rial
    post_run(run=eid_run, actor=manager_user)
    lines = {line.account.code: (line.debit, line.credit)
             for line in eid_run.journal_entry.lines.all()}
    assert lines["2110"][0] == slip.eid_accrual_rial
    assert lines["6110"][0] == eid_slip.eid_rial - slip.eid_accrual_rial
    assert lines["2107"][1] == eid_slip.net_rial


def test_treasury_payments_close_payables_and_reverse(payroll_business, manager_user):
    run = _posted_monthly(payroll_business, manager_user)
    # Review 2026-12-13: payroll payments now obey the negative-balance
    # policy; this empty account allows it with a confirmed warning.
    bank = FinancialAccount.objects.create(
        business=payroll_business, account_type=FinancialAccount.TYPE_BANK, name="بانک اصلی",
        negative_balance_policy=FinancialAccount.NEG_ALLOW_WITH_WARNING,
    )
    for kind, code in (("net", "2107"), ("insurance", "2108"), ("tax", "2109")):
        remaining = run_remaining(run, kind)
        if remaining == 0:
            with pytest.raises(ValidationError):
                pay_run_obligation(run=run, actor=manager_user, kind=kind,
                                   financial_account=bank,
                                   effective_date=datetime.date(2026, 12, 22))
            continue
        payment = pay_run_obligation(run=run, actor=manager_user, kind=kind,
                                     financial_account=bank,
                                     effective_date=datetime.date(2026, 12, 22),
                                     confirm_warnings=True)
        assert payment.amount_rial == remaining
        assert run_remaining(run, kind) == 0
        assert _balance(payroll_business, code) == 0
    assert CashMovement.objects.filter(source_type="payroll_payment").count() == 2
    # Run cannot reverse while payments stand.
    with pytest.raises(ValidationError):
        reverse_run(run=run, actor=manager_user,
                    effective_date=datetime.date(2026, 12, 23), reason="تست")
    for payment in PayrollPayment.objects.filter(run=run):
        reverse_payment(payment=payment, actor=manager_user,
                        effective_date=datetime.date(2026, 12, 23), reason="تست")
    assert run_remaining(run, "net") > 0
    reverse_run(run=run, actor=manager_user,
                effective_date=datetime.date(2026, 12, 24), reason="تست")
    run.refresh_from_db()
    assert run.status == "reversed"


def test_production_labor_link_and_warning(payroll_business, manager_user):
    from apps.inventory.models import Item
    from apps.inventory.services import create_item, ensure_default_warehouse
    from apps.production.models import BillOfMaterials, ProductionOrder

    run = _posted_monthly(payroll_business, manager_user)
    slip = run.payslips.get()
    product = create_item(business=payroll_business, item_type=Item.TYPE_GOODS,
                          code="SEEDLING", name="نهال", actor=manager_user)
    warehouse = ensure_default_warehouse(payroll_business)
    bom = BillOfMaterials.objects.create(
        business=payroll_business, product=product, output_qty_milli=1000
    )
    order = ProductionOrder.objects.create(
        business=payroll_business, bom=bom, warehouse=warehouse,
        effective_date=datetime.date(2026, 12, 21), produced_qty_milli=10_000,
        labor_rial=500_000,
    )
    assert production_labor_warning(order)
    link_production_labor(production_order=order, payslip=slip, actor=manager_user,
                          amount_rial=500_000)
    assert production_labor_warning(order) == ""
    with pytest.raises(ValidationError):
        link_production_labor(production_order=order, payslip=slip, actor=manager_user,
                              amount_rial=1)

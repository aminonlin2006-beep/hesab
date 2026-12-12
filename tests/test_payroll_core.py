"""Phase 6 payroll core: calculation, balanced P-35 posting, reversal, UI."""

import datetime

import pytest
from django.urls import reverse

from apps.core.models import BusinessMembership
from apps.ledger.models import Account, JournalEntry
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.payroll.models import Employee, PayrollRun
from apps.payroll.services import build_run, calculate_payslip, get_or_create_parameter, post_run, reverse_run, tax_for
from apps.payroll.models import DEFAULT_TAX_BRACKETS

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


def test_labour_insured_minimum_wage_matches_research_example(payroll_business):
    param = get_or_create_parameter(payroll_business, 1405)
    emp = _employee(payroll_business)
    slip = calculate_payslip(emp, param, days_worked=30, days_in_month=30)
    # Research example: single, no seniority, 30 days.
    assert slip["gross_rial"] == 218_255_500
    assert slip["insurance_base_rial"] == 218_255_500
    assert slip["employee_insurance_rial"] == 15_277_885
    assert slip["employer_insurance_rial"] + slip["unemployment_rial"] == 50_198_765
    assert slip["tax_rial"] == 0
    assert slip["net_rial"] == 218_255_500 - 15_277_885


def test_labour_married_child_seniority_child_excluded_from_insurance(payroll_business):
    param = get_or_create_parameter(payroll_business, 1405)
    emp = _employee(payroll_business, is_married=True, eligible_children=1, seniority_eligible=True)
    slip = calculate_payslip(emp, param, days_worked=30, days_in_month=30)
    assert slip["gross_rial"] == 244_881_050
    assert slip["insurance_base_rial"] == 228_255_500
    assert slip["employee_insurance_rial"] == 15_977_885
    assert slip["tax_rial"] == 0


def test_insurable_housing_is_separate_parameter_default_unchanged(payroll_business):
    param = get_or_create_parameter(payroll_business, 1405)
    emp = _employee(payroll_business)
    default = calculate_payslip(emp, param, days_worked=30, days_in_month=30)
    # Default: insurable housing equals paid housing, behaviour unchanged.
    assert default["housing_insurable_rial"] == default["housing_rial"] == 30_000_000
    assert default["insurance_base_rial"] == 218_255_500
    # Unclear-status parameter lowered (e.g. the first circular's 9M):
    # gross/pay unchanged, only the insurance base drops by the difference.
    param.housing_insurable_monthly_rial = 9_000_000
    slip = calculate_payslip(emp, param, days_worked=30, days_in_month=30)
    assert slip["gross_rial"] == default["gross_rial"]
    assert slip["housing_rial"] == 30_000_000
    assert slip["housing_insurable_rial"] == 9_000_000
    assert slip["insurance_base_rial"] == 218_255_500 - 21_000_000
    assert slip["employee_insurance_rial"] == 13_807_885
    # Insurable part can never exceed the housing actually paid.
    param.housing_insurable_monthly_rial = 50_000_000
    slip = calculate_payslip(emp, param, days_worked=30, days_in_month=30)
    assert slip["housing_insurable_rial"] == 30_000_000
    assert slip["insurance_base_rial"] == 218_255_500


def test_consumable_allowance_separate_from_bon_not_insurable_not_tax_exempt(payroll_business):
    param = get_or_create_parameter(payroll_business, 1405)
    emp = _employee(payroll_business)
    default = calculate_payslip(emp, param, days_worked=30, days_in_month=30)
    assert param.bon_monthly_rial == 22_000_000
    assert param.consumable_allowance_monthly_rial == 0
    assert default["consumable_allowance_rial"] == 0
    param.consumable_allowance_monthly_rial = 30_000_000
    slip = calculate_payslip(emp, param, days_worked=30, days_in_month=30)
    # Bon stays 22M (never silently 52M); consumables are a separate line.
    assert slip["bon_rial"] == 22_000_000
    assert slip["consumable_allowance_rial"] == 30_000_000
    assert slip["gross_rial"] == default["gross_rial"] + 30_000_000
    # Not insurable: insurance base and employee share unchanged.
    assert slip["insurance_base_rial"] == default["insurance_base_rial"]
    assert slip["employee_insurance_rial"] == default["employee_insurance_rial"]
    # Not auto-removed from the salary-tax base.
    assert slip["tax_base_rial"] == default["tax_base_rial"] + 30_000_000


def test_agreed_uninsured_temporary_no_insurance_tax_still_applies(payroll_business):
    param = get_or_create_parameter(payroll_business, 1405)
    emp = _employee(
        payroll_business, wage_type=Employee.WAGE_AGREED, is_insured=False,
        is_temporary=True, agreed_monthly_rial=600_000_000,
    )
    slip = calculate_payslip(emp, param, days_worked=15, days_in_month=30)
    assert slip["gross_rial"] == 300_000_000
    assert slip["employee_insurance_rial"] == 0
    assert slip["employer_insurance_rial"] == 0
    assert slip["tax_rial"] == 0  # under 400M exemption after proration


def test_tax_brackets_progressive():
    assert tax_for(380_000_000, DEFAULT_TAX_BRACKETS) == 0
    assert tax_for(500_000_000, DEFAULT_TAX_BRACKETS) == 10_000_000
    assert tax_for(900_000_000, DEFAULT_TAX_BRACKETS) == 55_000_000


def test_run_posts_balanced_and_reverses(payroll_business, manager_user):
    for i in range(4):
        _employee(payroll_business, first_name=f"بیمه{i}")
    _employee(
        payroll_business, first_name="موقت", is_insured=False, is_temporary=True,
        wage_type=Employee.WAGE_AGREED, agreed_monthly_rial=200_000_000,
        other_deductions_monthly_rial=10_000_000,
    )
    run = build_run(
        business=payroll_business, actor=manager_user, year=1405, month=9,
        days_in_month=30, effective_date=datetime.date(2026, 12, 21),
    )
    assert run.payslips.count() == 5
    entry = post_run(run=run, actor=manager_user)
    lines = list(entry.lines.all())
    assert sum(line.debit for line in lines) == sum(line.credit for line in lines)
    by_code = {line.account.code: line for line in lines}
    assert by_code["6101"].debit == 4 * 218_255_500 + 200_000_000
    assert by_code["2108"].credit == 4 * 65_476_650
    assert by_code["2102"].credit == 10_000_000
    for code in ("2107", "2108", "2109", "6109"):
        assert Account.objects.filter(business=payroll_business, code=code).exists()
    run.refresh_from_db()
    assert run.status == PayrollRun.STATUS_POSTED
    reversal = reverse_run(
        run=run, actor=manager_user, effective_date=datetime.date(2026, 12, 22),
        reason="اصلاح لیست",
    )
    assert reversal.status == JournalEntry.STATUS_POSTED
    run.refresh_from_db()
    assert run.status == PayrollRun.STATUS_REVERSED


def test_payroll_pages_open_empty(client, payroll_business, manager_user):
    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = payroll_business.pk
    session.save()
    for name in (
        "payroll:run_list", "payroll:employee_list", "payroll:employee_create",
        "payroll:parameters",
    ):
        response = client.get(reverse(name))
        assert response.status_code == 200, name
    # Unclear-status labels are visible in the interface, not hidden.
    content = client.get(reverse("payroll:parameters")).content.decode()
    assert "حق مسکن مشمول بیمه" in content and "نامشخص" in content
    assert "کمک‌هزینهٔ اقلام مصرفی" in content

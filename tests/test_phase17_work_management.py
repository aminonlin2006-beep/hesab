"""Phase 17: work management — supervisor scope, confirmation, payroll link."""

import datetime

import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse

from apps.core.models import BusinessMembership, User
from apps.core.modules import module_enabled
from apps.core.navigation import assembled_sections
from apps.core.permissions import ROLE_OPERATOR
from apps.core.types import jalali_to_gregorian, today_tehran
from apps.payroll.models import Employee
from apps.payroll.services import build_run
from apps.workmgmt.models import WorkAssignment, WorkPlan
from apps.workmgmt.services import (
    confirm_plan,
    create_plan,
    labor_cost_report,
    record_completion,
)

pytestmark = pytest.mark.django_db


def _login(client, business, user):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = business.id
    session.save()


@pytest.fixture
def supervisor(db, business, roles):
    user = User.objects.create_user(username="sup_ali", password="StrongPass123!")
    BusinessMembership.objects.create(
        business=business, user=user, role=roles[ROLE_OPERATOR],
        extra_permissions=["work_supervise"], is_active=True,
    )
    return user


@pytest.fixture
def workers(db, business):
    return [
        Employee.objects.create(business=business, first_name="کارگر", last_name=f"شماره{i}")
        for i in (1, 2)
    ]


def _enable(business):
    business.work_management_enabled = True
    business.save(update_fields=["work_management_enabled"])


def _plan(business, manager, supervisor, workers, date=None):
    return create_plan(
        business=business, actor=manager, date=date or today_tehran(),
        location_name="گلخانهٔ ۱", work_type_name="قلمه‌زنی",
        supervisor=supervisor, employee_ids=[w.pk for w in workers],
        title="قلمهٔ امروز",
    )


def test_toggle_off_by_default_closes_pages_and_menu(client, business, manager_user):
    assert business.work_management_enabled is False
    assert module_enabled(business, "work_management") is False
    assert "work_management" not in [s["id"] for s in assembled_sections(business)]
    _login(client, business, manager_user)
    resp = client.get(reverse("workmgmt:plan_list"))
    assert resp.status_code == 200
    assert "خاموش است و صفحه‌هایش بسته‌اند" in resp.content.decode()
    # Toggle on through settings, then off again; data path opens/closes.
    client.post(reverse("core:settings_mode"), {
        "module_payroll": "on", "module_production": "on",
        "module_work_management": "on",
    })
    business.refresh_from_db()
    assert business.work_management_enabled is True
    assert "work_management" in [s["id"] for s in assembled_sections(business)]
    resp = client.get(reverse("workmgmt:plan_list"))
    assert "کارهای امروز" in resp.content.decode()


def test_supervisor_records_only_own_plans(
    client, business, manager_user, supervisor, workers, make_member
):
    _enable(business)
    own = _plan(business, manager_user, supervisor, workers)
    other_sup = make_member("sup_other", ROLE_OPERATOR)
    BusinessMembership.objects.filter(user=other_sup).update(
        extra_permissions=["work_supervise"]
    )
    foreign = _plan(business, manager_user, other_sup, workers)
    _login(client, business, supervisor)
    resp = client.get(reverse("workmgmt:plan_list"))
    body = resp.content.decode()
    assert resp.status_code == 200 and "قلمهٔ امروز" in body
    # Another supervisor's plan does not exist for this supervisor.
    assert client.get(reverse("workmgmt:plan_detail", args=[foreign.pk])).status_code == 404
    with pytest.raises(PermissionDenied):
        record_completion(
            plan=foreign, actor=supervisor, status=WorkPlan.STATUS_DONE,
            present_employee_ids=[workers[0].pk],
        )
    # Group completion on own plan, online.
    resp = client.post(reverse("workmgmt:plan_detail", args=[own.pk]), {
        "action": "record", "status": "partial", "present": [str(workers[0].pk)],
    })
    assert resp.status_code == 302
    own.refresh_from_db()
    assert own.status == WorkPlan.STATUS_PARTIAL
    assert own.recorded_by_id == supervisor.pk
    present = {a.employee_id: a.present for a in own.assignments.all()}
    assert present == {workers[0].pk: True, workers[1].pk: False}
    # Supervisor cannot confirm or create plans.
    with pytest.raises(PermissionDenied):
        confirm_plan(plan=own, actor=supervisor)
    assert client.get(reverse("workmgmt:plan_create")).status_code == 403
    assert client.get(reverse("workmgmt:cost_report")).status_code == 403


def test_cancelled_plan_zeroes_attendance_and_confirmation_locks(
    business, manager_user, supervisor, workers
):
    _enable(business)
    plan = _plan(business, manager_user, supervisor, workers)
    record_completion(
        plan=plan, actor=supervisor, status=WorkPlan.STATUS_DONE,
        present_employee_ids=[w.pk for w in workers],
    )
    record_completion(
        plan=plan, actor=supervisor, status=WorkPlan.STATUS_CANCELLED,
        present_employee_ids=[w.pk for w in workers],
    )
    assert set(plan.assignments.values_list("attendance_days_milli", flat=True)) == {0}
    confirm_plan(plan=plan, actor=manager_user)
    with pytest.raises(Exception):
        record_completion(
            plan=plan, actor=supervisor, status=WorkPlan.STATUS_DONE,
            present_employee_ids=[workers[0].pk],
        )


def test_confirmed_work_feeds_payroll_once_and_cost_report(
    business, manager_user, supervisor, workers
):
    _enable(business)
    # Two confirmed days in Azar 1405 for worker 1, one for worker 2.
    for day in (2, 3):
        plan = _plan(
            business, manager_user, supervisor, workers,
            date=jalali_to_gregorian(f"1405/09/{day:02d}"),
        )
        record_completion(
            plan=plan, actor=supervisor, status=WorkPlan.STATUS_DONE,
            present_employee_ids=[workers[0].pk] + ([workers[1].pk] if day == 2 else []),
        )
        confirm_plan(plan=plan, actor=manager_user)
    # An unconfirmed plan must not reach payroll.
    plan = _plan(
        business, manager_user, supervisor, workers,
        date=jalali_to_gregorian("1405/09/04"),
    )
    record_completion(
        plan=plan, actor=supervisor, status=WorkPlan.STATUS_DONE,
        present_employee_ids=[w.pk for w in workers],
    )
    run = build_run(
        business=business, actor=manager_user, year=1405, month=9,
        days_in_month=30, effective_date=datetime.date(2026, 12, 21),
    )
    slips = {s.employee_id: s for s in run.payslips.all()}
    assert slips[workers[0].pk].days_worked == 2
    assert slips[workers[1].pk].days_worked == 1
    linked = WorkAssignment.objects.filter(payroll_run=run)
    assert linked.count() == 3
    # Rebuilding the same draft does not double-count.
    run = build_run(
        business=business, actor=manager_user, year=1405, month=9,
        days_in_month=30, effective_date=datetime.date(2026, 12, 21),
    )
    slips = {s.employee_id: s for s in run.payslips.all()}
    assert slips[workers[0].pk].days_worked == 2
    assert WorkAssignment.objects.filter(payroll_run=run).count() == 3
    report = labor_cost_report(business)
    assert report["total_rial"] > 0
    assert report["by_location"][0]["plan__location__name"] == "گلخانهٔ ۱"
    assert report["by_type"][0]["plan__work_type__name"] == "قلمه‌زنی"
    assert report["by_location"][0]["days_milli"] == 3000


def test_dashboard_shows_today_work_for_supervisor(
    client, business, manager_user, supervisor, workers
):
    _enable(business)
    _plan(business, manager_user, supervisor, workers)
    _login(client, business, supervisor)
    resp = client.get(reverse("core:dashboard"))
    assert resp.status_code == 200
    assert "کارهای امروز" in resp.content.decode()


def test_work_cost_shares_add_up_to_the_employer_cost(business, manager_user, supervisor, workers):
    """Review 2026-12-14 (M-H22, Gemini G-5): per employee the shares are exact
    (largest remainder) and never more than the payslip's employer cost."""
    _enable(business)
    for day in (2, 3, 5):
        plan = _plan(business, manager_user, supervisor, workers, date=jalali_to_gregorian(f"1405/09/{day:02d}"))
        record_completion(plan=plan, actor=supervisor, status=WorkPlan.STATUS_DONE,
                          present_employee_ids=[workers[0].pk])
        confirm_plan(plan=plan, actor=manager_user)
    run = build_run(business=business, actor=manager_user, year=1405, month=9,
                    days_in_month=30, effective_date=datetime.date(2026, 12, 21))
    slip = run.payslips.get(employee=workers[0])
    shares = list(WorkAssignment.objects.filter(payroll_run=run, employee=workers[0])
                  .values_list("labor_cost_rial", flat=True))
    assert len(shares) == 3
    assert sum(shares) == slip.employer_cost_rial
    assert max(shares) - min(shares) <= 1

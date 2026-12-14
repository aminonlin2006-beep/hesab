"""Work-management services: plans, group completion, payroll connection."""

from __future__ import annotations

import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.core.models import Business, User
from apps.core.services import has_business_permission
from apps.core.types import gregorian_to_jalali, jalali_to_gregorian
from apps.payroll.models import Employee, PayrollRun
from apps.workmgmt.models import WorkAssignment, WorkLocation, WorkPlan, WorkType

PERM_WORK_MANAGE = "work_manage"
PERM_WORK_SUPERVISE = "work_supervise"


def can_manage_work(user: User, business: Business) -> bool:
    return (
        has_business_permission(user, business, PERM_WORK_MANAGE)
        or has_business_permission(user, business, "manage_settings")
    )


def can_supervise_work(user: User, business: Business) -> bool:
    return can_manage_work(user, business) or has_business_permission(
        user, business, PERM_WORK_SUPERVISE
    )


def visible_plans(user: User, business: Business):
    """Managers see all plans; a supervisor only their own."""
    qs = WorkPlan.objects.filter(business=business).select_related(
        "location", "work_type", "supervisor"
    )
    if can_manage_work(user, business):
        return qs
    if has_business_permission(user, business, PERM_WORK_SUPERVISE):
        return qs.filter(supervisor=user)
    return qs.none()


@transaction.atomic
def create_plan(
    *, business: Business, actor: User, date: datetime.date,
    location_name: str, work_type_name: str, supervisor: User,
    employee_ids: list[int], title: str = "", note: str = "",
) -> WorkPlan:
    if not can_manage_work(actor, business):
        raise PermissionDenied("مجوز مدیریت برنامهٔ کار ندارید.")
    location_name = (location_name or "").strip()
    work_type_name = (work_type_name or "").strip()
    if not location_name or not work_type_name:
        raise ValidationError("محل کار و نوع کار لازم است.")
    employees = list(
        Employee.objects.filter(business=business, is_active=True, pk__in=employee_ids)
    )
    if not employees:
        raise ValidationError("دست‌کم یک کارگر انتخاب کنید.")
    location, _ = WorkLocation.objects.get_or_create(business=business, name=location_name)
    work_type, _ = WorkType.objects.get_or_create(business=business, name=work_type_name)
    plan = WorkPlan.objects.create(
        business=business, date=date, location=location, work_type=work_type,
        title=(title or "").strip(), note=(note or "").strip(),
        supervisor=supervisor, created_by=actor,
    )
    WorkAssignment.objects.bulk_create(
        [WorkAssignment(plan=plan, employee=employee) for employee in employees]
    )
    return plan


@transaction.atomic
def record_completion(
    *, plan: WorkPlan, actor: User, status: str, present_employee_ids: list[int],
) -> WorkPlan:
    """Group completion by the plan's supervisor (or a manager), online."""
    plan = WorkPlan.objects.select_for_update().get(pk=plan.pk)
    if not can_manage_work(actor, plan.business):
        if not (
            has_business_permission(actor, plan.business, PERM_WORK_SUPERVISE)
            and plan.supervisor_id == actor.pk
        ):
            raise PermissionDenied("سرکارگر فقط کارهای خودش را ثبت می‌کند.")
    if plan.is_confirmed:
        raise ValidationError("کارکرد این برنامه تأیید شده و قابل تغییر نیست.")
    if status not in (WorkPlan.STATUS_DONE, WorkPlan.STATUS_PARTIAL, WorkPlan.STATUS_CANCELLED):
        raise ValidationError("وضعیت انجام نامعتبر است.")
    present_ids = set(present_employee_ids or [])
    for assignment in plan.assignments.select_related("employee"):
        present = status != WorkPlan.STATUS_CANCELLED and assignment.employee_id in present_ids
        assignment.present = present
        assignment.attendance_days_milli = 1000 if present else 0
        assignment.save(update_fields=["present", "attendance_days_milli", "updated_at"])
    plan.status = status
    plan.recorded_by = actor
    plan.recorded_at = timezone.now()
    plan.save(update_fields=["status", "recorded_by", "recorded_at", "updated_at"])
    return plan


@transaction.atomic
def confirm_plan(*, plan: WorkPlan, actor: User) -> WorkPlan:
    """Manager confirmation: only confirmed attendance reaches payroll."""
    if not can_manage_work(actor, plan.business):
        raise PermissionDenied("تأیید کارکرد با مدیر برنامهٔ کار است.")
    plan = WorkPlan.objects.select_for_update().get(pk=plan.pk)
    if plan.status == WorkPlan.STATUS_PLANNED:
        raise ValidationError("انجام کار هنوز ثبت نشده است.")
    if not plan.is_confirmed:
        plan.confirmed_by = actor
        plan.confirmed_at = timezone.now()
        plan.save(update_fields=["confirmed_by", "confirmed_at", "updated_at"])
    return plan


def _jalali_month_bounds(year: int, month: int) -> tuple[datetime.date, datetime.date]:
    start = jalali_to_gregorian(f"{year}/{month:02d}/01")
    if month == 12:
        end = jalali_to_gregorian(f"{year + 1}/01/01") - datetime.timedelta(days=1)
    else:
        end = jalali_to_gregorian(f"{year}/{month + 1:02d}/01") - datetime.timedelta(days=1)
    return start, end


@transaction.atomic
def apply_confirmed_work_to_run(run: PayrollRun) -> int:
    """Feed confirmed attendance of the run's Jalali month into its payslips.

    Each assignment links to exactly one non-reversed run, so rebuilding
    the same draft never double-counts and another month/run cannot reuse
    it. Days are exact milli-days; the payslip keeps whole days (half-up)
    because payroll prorates by whole days. Returns assignments linked.
    """
    from apps.payroll.services import calculate_payslip

    if run.status != PayrollRun.STATUS_DRAFT or run.kind != PayrollRun.KIND_MONTHLY:
        return 0
    start, end = _jalali_month_bounds(run.year, run.month)
    assignments = list(
        WorkAssignment.objects.select_for_update(of=("self",))
        .filter(
            plan__business=run.business,
            plan__date__gte=start,
            plan__date__lte=end,
            plan__confirmed_at__isnull=False,
            attendance_days_milli__gt=0,
        )
        .filter(
            Q(payroll_run__isnull=True)
            | Q(payroll_run=run)
            | Q(payroll_run__status=PayrollRun.STATUS_REVERSED)
        )
        .select_related("plan", "employee")
    )
    if not assignments:
        return 0
    days_milli_by_employee: dict[int, int] = {}
    for assignment in assignments:
        days_milli_by_employee[assignment.employee_id] = (
            days_milli_by_employee.get(assignment.employee_id, 0)
            + assignment.attendance_days_milli
        )
    slips = {slip.employee_id: slip for slip in run.payslips.select_related("employee")}
    for employee_id, days_milli in days_milli_by_employee.items():
        slip = slips.get(employee_id)
        if slip is None:
            continue
        days = int(
            (Decimal(days_milli) / 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        days = min(days, run.days_in_month)
        values = calculate_payslip(
            slip.employee, run.parameter, days_worked=days,
            days_in_month=run.days_in_month,
            overtime_hours_milli=slip.overtime_hours_milli,
            night_hours_milli=slip.night_hours_milli,
            holiday_days=slip.holiday_days,
            paid_leave_days=slip.paid_leave_days,
            sick_leave_days=slip.sick_leave_days,
            unpaid_leave_days=slip.unpaid_leave_days,
            shift_type=slip.shift_type,
        )
        for field, value in values.items():
            setattr(slip, field, value)
        slip.save()
    # Cost snapshot: employer cost shared by exact attendance days.
    # Review 2026-12-14 (M-H22): per employee the shares never exceed the
    # payslip's employer cost and add up exactly (largest remainder).
    from apps.commerce.services import allocate_proportional

    by_employee: dict[int, list] = {}
    for assignment in assignments:
        by_employee.setdefault(assignment.employee_id, []).append(assignment)
    linked = 0
    for employee_id, items in by_employee.items():
        slip = slips.get(employee_id)
        if slip is None or slip.days_worked <= 0:
            continue
        weights = [a.attendance_days_milli for a in items]
        total = min(
            int(
                (
                    Decimal(slip.employer_cost_rial) * Decimal(sum(weights))
                    / Decimal(slip.days_worked * 1000)
                ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            ),
            slip.employer_cost_rial,
        )
        for assignment, share in zip(items, allocate_proportional(total, weights)):
            assignment.payroll_run = run
            assignment.labor_cost_rial = share
            assignment.save(update_fields=["payroll_run", "labor_cost_rial", "updated_at"])
            linked += 1
    return linked


def labor_cost_report(business: Business, *, date_from=None, date_to=None) -> dict:
    """Employer labour cost by location and by work type (linked snapshots)."""
    qs = WorkAssignment.objects.filter(
        plan__business=business, payroll_run__isnull=False,
    ).exclude(payroll_run__status=PayrollRun.STATUS_REVERSED)
    if date_from:
        qs = qs.filter(plan__date__gte=date_from)
    if date_to:
        qs = qs.filter(plan__date__lte=date_to)
    by_location = list(
        qs.values("plan__location__name")
        .annotate(days_milli=Sum("attendance_days_milli"), cost_rial=Sum("labor_cost_rial"))
        .order_by("-cost_rial")
    )
    by_type = list(
        qs.values("plan__work_type__name")
        .annotate(days_milli=Sum("attendance_days_milli"), cost_rial=Sum("labor_cost_rial"))
        .order_by("-cost_rial")
    )
    total = qs.aggregate(cost=Sum("labor_cost_rial"))["cost"] or 0
    return {"by_location": by_location, "by_type": by_type, "total_rial": int(total)}


def today_plans(user: User, business: Business, today: datetime.date):
    if not getattr(business, "work_management_enabled", False):
        return WorkPlan.objects.none()
    return visible_plans(user, business).filter(date=today)


def plan_jalali_label(plan: WorkPlan) -> str:
    j = gregorian_to_jalali(plan.date)
    return f"{j.year}/{j.month:02d}/{j.day:02d}"

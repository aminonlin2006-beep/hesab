"""Work management phase 1: daily plans, supervisor completion, payroll link.

Online only (user decision). A supervisor is a separate user account with
the limited ``work_supervise`` permission and sees/records only plans whose
supervisor is that user. Confirmed attendance feeds the monthly payroll
run once; the assignment keeps its payroll link so it cannot count twice.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from apps.core.models import Business, User
from apps.payroll.models import Employee, PayrollRun


class WorkLocation(models.Model):
    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="work_locations")
    name = models.CharField("محل کار", max_length=120)
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["business", "name"], name="work_location_business_name_uniq"),
        ]

    def __str__(self) -> str:
        return self.name


class WorkType(models.Model):
    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="work_types")
    name = models.CharField("نوع کار", max_length=120)
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["business", "name"], name="work_type_business_name_uniq"),
        ]

    def __str__(self) -> str:
        return self.name


class WorkPlan(models.Model):
    STATUS_PLANNED = "planned"
    STATUS_DONE = "done"
    STATUS_PARTIAL = "partial"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_PLANNED, "برنامه‌ریزی‌شده"),
        (STATUS_DONE, "انجام‌شده"),
        (STATUS_PARTIAL, "نیمه‌تمام"),
        (STATUS_CANCELLED, "لغوشده"),
    ]

    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="work_plans")
    date = models.DateField("تاریخ کار")
    location = models.ForeignKey(WorkLocation, on_delete=models.PROTECT, related_name="plans")
    work_type = models.ForeignKey(WorkType, on_delete=models.PROTECT, related_name="plans")
    title = models.CharField("عنوان کار", max_length=160, blank=True)
    note = models.TextField("توضیح", blank=True)
    supervisor = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="supervised_work_plans"
    )
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_PLANNED)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="created_work_plans")
    recorded_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True,
        related_name="recorded_work_plans",
    )
    recorded_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True,
        related_name="confirmed_work_plans",
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [models.Index(fields=["business", "date", "status"])]

    @property
    def is_confirmed(self) -> bool:
        return self.confirmed_at is not None

    def __str__(self) -> str:
        return self.title or f"{self.work_type} — {self.location}"


class WorkAssignment(models.Model):
    """One worker on one plan; attendance and payroll link are snapshots."""

    plan = models.ForeignKey(WorkPlan, on_delete=models.CASCADE, related_name="assignments")
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="work_assignments")
    present = models.BooleanField("حاضر بوده", default=False)
    attendance_days_milli = models.BigIntegerField("کارکرد ثبت‌شده (هزارم روز)", default=0)
    payroll_run = models.ForeignKey(
        PayrollRun, on_delete=models.PROTECT, null=True, blank=True,
        related_name="work_assignments",
    )
    # Employer-cost share snapshot taken when linked to a payroll run.
    labor_cost_rial = models.BigIntegerField("سهم هزینهٔ دستمزد (ریال)", default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["employee__last_name", "employee__first_name"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "employee"], name="work_assignment_plan_employee_uniq"),
            models.CheckConstraint(
                condition=Q(attendance_days_milli__gte=0, attendance_days_milli__lte=1000),
                name="work_assignment_days_range",
            ),
            models.CheckConstraint(condition=Q(labor_cost_rial__gte=0), name="work_assignment_cost_nonneg"),
        ]

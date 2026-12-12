"""Minimal Persian payroll UI on existing templates (no redesign, phase 6)."""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.core.context_processors import get_request_business
from apps.core.form_inputs import parse_form_date
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import today_tehran
from apps.payroll.models import Employee, PayrollRun
from apps.payroll.services import PERM_PAYROLL, build_run, post_run, reverse_run, run_totals


class EmployeeForm(forms.ModelForm):
    class Meta:
        model = Employee
        fields = [
            "first_name", "last_name", "national_code", "insurance_number",
            "job_title", "job_code", "is_insured", "is_temporary", "wage_type",
            "agreed_monthly_rial", "extra_allowances_monthly_rial",
            "other_deductions_monthly_rial", "is_married", "eligible_children",
            "seniority_eligible", "tax_applies", "is_active",
        ]


def _business(request: HttpRequest):
    business, _ = get_request_business(request)
    if business is not None:
        require_business_permission(
            request.user, business, PERM_PAYROLL, resource_type="Payroll",
            ip_address=extract_client_ip(request),
        )
    return business


@login_required
def employee_list_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    employees = Employee.objects.filter(business=business)
    return render(request, "payroll/employee_list.html", {"employees": employees})


@login_required
@require_http_methods(["GET", "POST"])
def employee_create_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    form = EmployeeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        employee = form.save(commit=False)
        employee.business = business
        employee.save()
        messages.success(request, "کارمند ثبت شد.")
        return redirect("payroll:employee_list")
    return render(request, "payroll/employee_form.html", {"form": form})


@login_required
@require_http_methods(["GET", "POST"])
def run_list_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    if request.method == "POST":
        try:
            run = build_run(
                business=business,
                actor=request.user,
                year=int(request.POST.get("year") or 0),
                month=int(request.POST.get("month") or 0),
                days_in_month=int(request.POST.get("days_in_month") or 30),
                effective_date=parse_form_date(request.POST.get("effective_date"), label="تاریخ سند"),
            )
        except (ValueError, ValidationError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "لیست حقوق ماهانه به‌صورت خودکار ساخته شد.")
            return redirect("payroll:run_detail", run_id=run.pk)
    runs = PayrollRun.objects.filter(business=business)
    return render(
        request, "payroll/run_list.html",
        {"runs": runs, "today": today_tehran().isoformat()},
    )


@login_required
@require_http_methods(["GET", "POST"])
def run_detail_view(request: HttpRequest, run_id: int) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    run = get_object_or_404(PayrollRun, pk=run_id, business=business)
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "post":
                post_run(run=run, actor=request.user)
                messages.success(request, "لیست حقوق ثبت قطعی شد و سند حسابداری آن ساخته شد.")
            elif action == "reverse":
                reverse_run(
                    run=run, actor=request.user, effective_date=today_tehran(),
                    reason="برگشت لیست حقوق",
                )
                messages.success(request, "لیست حقوق برگشت خورد.")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect("payroll:run_detail", run_id=run.pk)
    return render(
        request, "payroll/run_detail.html",
        {"run": run, "payslips": run.payslips.select_related("employee"), "totals": run_totals(run)},
    )

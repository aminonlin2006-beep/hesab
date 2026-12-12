"""Mobile-friendly minimal Persian UI (uniform indigo, no redesign)."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.core.context_processors import get_request_business
from apps.core.form_inputs import parse_form_date
from apps.core.models import BusinessMembership
from apps.core.modules import module_disabled_response
from apps.core.types import today_tehran
from apps.payroll.models import Employee
from apps.workmgmt.models import WorkPlan
from apps.workmgmt.services import (
    can_manage_work,
    can_supervise_work,
    confirm_plan,
    create_plan,
    labor_cost_report,
    plan_jalali_label,
    record_completion,
    visible_plans,
)


def _business(request: HttpRequest):
    business, _ = get_request_business(request)
    return business


def _closed(request, business):
    return module_disabled_response(request, business, "work_management")


@login_required
@require_http_methods(["GET"])
def plan_list_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = _closed(request, business)
    if closed is not None:
        return closed
    if not can_supervise_work(request.user, business):
        raise PermissionDenied("مجوز مدیریت کار و کارگر ندارید.")
    plans = visible_plans(request.user, business).prefetch_related("assignments")
    if request.GET.get("all") != "1":
        plans = plans.filter(date=today_tehran())
    rows = [{"plan": plan, "jalali": plan_jalali_label(plan)} for plan in plans]
    return render(
        request, "workmgmt/plan_list.html",
        {"rows": rows, "can_manage": can_manage_work(request.user, business),
         "show_all": request.GET.get("all") == "1"},
    )


@login_required
@require_http_methods(["GET", "POST"])
def plan_create_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = _closed(request, business)
    if closed is not None:
        return closed
    if not can_manage_work(request.user, business):
        raise PermissionDenied("ساخت برنامهٔ کار با مدیر است.")
    if request.method == "POST":
        supervisor_id = int(request.POST.get("supervisor") or 0)
        membership = get_object_or_404(
            BusinessMembership, business=business, user_id=supervisor_id, is_active=True
        )
        try:
            plan = create_plan(
                business=business, actor=request.user,
                date=parse_form_date(request.POST.get("date"), label="تاریخ کار"),
                location_name=request.POST.get("location") or "",
                work_type_name=request.POST.get("work_type") or "",
                supervisor=membership.user,
                employee_ids=[int(v) for v in request.POST.getlist("employees")],
                title=request.POST.get("title") or "",
                note=request.POST.get("note") or "",
            )
        except (ValueError, ValidationError) as exc:
            messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
        else:
            messages.success(request, "برنامهٔ کار ساخته شد.")
            return redirect("workmgmt:plan_detail", plan_id=plan.pk)
    supervisors = BusinessMembership.objects.filter(
        business=business, is_active=True
    ).select_related("user")
    return render(
        request, "workmgmt/plan_form.html",
        {
            "employees": Employee.objects.filter(business=business, is_active=True),
            "supervisors": supervisors,
            "today": today_tehran().isoformat(),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def plan_detail_view(request: HttpRequest, plan_id: int) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = _closed(request, business)
    if closed is not None:
        return closed
    # Supervisor scope is enforced here: another supervisor's plan is 404.
    plan = get_object_or_404(
        visible_plans(request.user, business).prefetch_related("assignments__employee"),
        pk=plan_id,
    )
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "record":
                record_completion(
                    plan=plan, actor=request.user,
                    status=request.POST.get("status") or "",
                    present_employee_ids=[
                        int(v) for v in request.POST.getlist("present")
                    ],
                )
                messages.success(request, "انجام کار ثبت شد.")
            elif action == "confirm":
                confirm_plan(plan=plan, actor=request.user)
                messages.success(request, "کارکرد تأیید شد و به لیست حقوق ماه می‌رسد.")
            else:
                raise ValidationError("کنش نامعتبر است.")
        except PermissionDenied:
            raise
        except (ValueError, ValidationError) as exc:
            messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
        return redirect("workmgmt:plan_detail", plan_id=plan.pk)
    return render(
        request, "workmgmt/plan_detail.html",
        {"plan": plan, "jalali": plan_jalali_label(plan),
         "can_manage": can_manage_work(request.user, business)},
    )


@login_required
@require_http_methods(["GET"])
def cost_report_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = _closed(request, business)
    if closed is not None:
        return closed
    if not can_manage_work(request.user, business):
        raise PermissionDenied("گزارش هزینهٔ دستمزد با مدیر است.")
    report = labor_cost_report(business)
    return render(request, "workmgmt/cost_report.html", {"report": report})

"""Minimal Persian payroll UI on existing templates (no redesign, phase 6)."""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.core.form_inputs import parse_form_amount
from apps.core.model_forms import HesabbModelForm
from apps.core.context_processors import get_request_business
from apps.core.modules import module_disabled_response
from apps.core.form_inputs import parse_form_date
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import gregorian_to_jalali, today_tehran, loose_milli
from apps.payroll.exports import build_dsk_export, build_tax_report_csv, dsk_problems, insured_slips
from apps.payroll.models import (
    Employee,
    PayrollParameter,
    PayrollPayment,
    PayrollRun,
    WorkshopProfile,
)
from apps.payroll.services import (
    PERM_PAYROLL,
    build_eid_run,
    build_leave_buyout_run,
    build_run,
    build_severance_run,
    get_or_create_parameter,
    leave_balance_days_milli,
    link_production_labor,
    pay_run_obligation,
    post_run,
    production_labor_warning,
    reverse_payment,
    reverse_run,
    run_remaining,
    run_totals,
)
from apps.production.models import ProductionOrder
from apps.treasury.models import FinancialAccount


class EmployeeForm(HesabbModelForm):
    class Meta:
        model = Employee
        fields = [
            "first_name", "last_name", "father_name", "national_code",
            "insurance_number", "id_number", "id_place", "id_issue_date",
            "birth_date", "sex", "nationality", "job_title", "job_code",
            "is_insured", "is_temporary", "wage_type",
            "agreed_monthly_rial", "extra_allowances_monthly_rial",
            "other_deductions_monthly_rial", "is_married", "eligible_children",
            "seniority_eligible", "opening_leave_balance_days_milli",
            "tax_applies", "start_date", "end_date",
            "is_active",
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
    closed = module_disabled_response(request, business, "payroll")
    if closed is not None:
        return closed
    employees = Employee.objects.filter(business=business)
    rows = [
        {"employee": employee,
         "leave_balance_days": leave_balance_days_milli(employee) / 1000}
        for employee in employees
    ]
    return render(request, "payroll/employee_list.html",
                  {"employees": employees, "rows": rows})


@login_required
@require_http_methods(["GET", "POST"])
def employee_create_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = module_disabled_response(request, business, "payroll")
    if closed is not None:
        return closed
    form = EmployeeForm(request.POST or None, unit=business.display_currency)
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
    closed = module_disabled_response(request, business, "payroll")
    if closed is not None:
        return closed
    if request.method == "POST" and request.POST.get("action") in ("severance", "leave_buyout"):
        action = request.POST.get("action")
        try:
            employee_id = int(request.POST.get("employee") or 0)
            amount_milli = loose_milli(request.POST.get("settlement_amount"))
            builder = build_severance_run if action == "severance" else build_leave_buyout_run
            run = builder(
                business=business, actor=request.user,
                year=int(request.POST.get("year") or 0),
                month=int(request.POST.get("month") or 0),
                effective_date=parse_form_date(request.POST.get("effective_date"), label="تاریخ سند"),
                **({"years_milli_by_employee": {employee_id: amount_milli}}
                   if action == "severance"
                   else {"days_milli_by_employee": {employee_id: amount_milli}}),
            )
        except (ValueError, ValidationError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "لیست تسویه ساخته شد.")
            return redirect("payroll:run_detail", run_id=run.pk)
    elif request.method == "POST" and request.POST.get("action") == "eid":
        try:
            run = build_eid_run(
                business=business, actor=request.user,
                year=int(request.POST.get("year") or 0),
                effective_date=parse_form_date(request.POST.get("effective_date"), label="تاریخ سند"),
            )
        except (ValueError, ValidationError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "لیست عیدی و پاداش پایان سال ساخته شد.")
            return redirect("payroll:run_detail", run_id=run.pk)
    elif request.method == "POST":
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
        {"runs": runs, "today": today_tehran().isoformat(),
         "employees": Employee.objects.filter(business=business)},
    )


@login_required
@require_http_methods(["GET", "POST"])
def run_detail_view(request: HttpRequest, run_id: int) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = module_disabled_response(request, business, "payroll")
    if closed is not None:
        return closed
    run = get_object_or_404(PayrollRun, pk=run_id, business=business)
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "post":
                post_run(run=run, actor=request.user)
                messages.success(request, "لیست حقوق ثبت قطعی شد و سند حسابداری آن ساخته شد.")
            elif action == "pay":
                account = get_object_or_404(
                    FinancialAccount, pk=request.POST.get("financial_account"), business=business
                )
                pay_run_obligation(
                    run=run, actor=request.user, kind=request.POST.get("kind") or "",
                    financial_account=account, effective_date=today_tehran(),
                    confirm_warnings=request.POST.get("confirm_warnings") == "on",
                )
                messages.success(request, "پرداخت ثبت شد و ماندهٔ پرداختنی بسته شد.")
            elif action == "reverse_payment":
                payment = get_object_or_404(PayrollPayment, pk=request.POST.get("payment"), run=run)
                reverse_payment(payment=payment, actor=request.user,
                                effective_date=today_tehran(), reason="برگشت پرداخت حقوق")
                messages.success(request, "پرداخت برگشت خورد.")
            elif action == "link_labor":
                order = get_object_or_404(
                    ProductionOrder, pk=request.POST.get("production_order"), business=business
                )
                slip = get_object_or_404(run.payslips, pk=request.POST.get("payslip"))
                link_production_labor(
                    production_order=order, payslip=slip, actor=request.user,
                    amount_rial=parse_form_amount(
                        request.POST.get("amount_rial"), business.display_currency, label="مبلغ"
                    ),
                )
                messages.success(request, "دستمزد کارت تولید به فیش پیوند خورد.")
            elif action == "rebuild":
                attendance = {}
                for slip in run.payslips.select_related("employee"):
                    eid = slip.employee_id
                    attendance[eid] = {
                        "days_worked": int(request.POST.get(f"att_{eid}_days") or run.days_in_month),
                        "overtime_hours_milli": loose_milli(request.POST.get(f"att_{eid}_overtime")),
                        "night_hours_milli": loose_milli(request.POST.get(f"att_{eid}_night")),
                        "holiday_days": int(request.POST.get(f"att_{eid}_holiday") or 0),
                        "paid_leave_days": int(request.POST.get(f"att_{eid}_paid_leave") or 0),
                        "sick_leave_days": int(request.POST.get(f"att_{eid}_sick") or 0),
                        "unpaid_leave_days": int(request.POST.get(f"att_{eid}_unpaid") or 0),
                        "shift_type": request.POST.get(f"att_{eid}_shift") or "none",
                    }
                build_run(business=business, actor=request.user, year=run.year,
                          month=run.month, days_in_month=run.days_in_month,
                          effective_date=run.effective_date,
                          attendance_by_employee=attendance)
                messages.success(request, "کارکرد و فوق‌العاده‌ها اعمال و لیست بازسازی شد.")
            elif action == "reverse":
                reverse_run(
                    run=run, actor=request.user, effective_date=today_tehran(),
                    reason="برگشت لیست حقوق",
                )
                messages.success(request, "لیست حقوق برگشت خورد.")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        except ValueError:
            messages.error(request, "ساعت اضافه‌کاری یا شب‌کاری باید عدد باشد (مثلاً ۲٫۵).")
        return redirect("payroll:run_detail", run_id=run.pk)
    profile = WorkshopProfile.objects.filter(business=business).first()
    return render(
        request, "payroll/run_detail.html",
        {
            "run": run,
            "payslips": run.payslips.select_related("employee"),
            "totals": run_totals(run),
            "dsk_problems": dsk_problems(run, profile, insured_slips(run)),
            "financial_accounts": FinancialAccount.objects.filter(business=business, is_active=True),
            "payments": run.payments.select_related("financial_account"),
            "remaining": {k: run_remaining(run, k) for k in ("net", "insurance", "tax")},
            "production_orders": ProductionOrder.objects.filter(business=business).order_by("-id")[:50],
            "labor_links": [link for slip in run.payslips.all()
                            for link in slip.production_labor_links.select_related("production_order")],
            "labor_warnings": [w for order in ProductionOrder.objects.filter(business=business)
                               if (w := production_labor_warning(order))],
        },
    )


class WorkshopProfileForm(HesabbModelForm):
    class Meta:
        model = WorkshopProfile
        fields = [
            "workshop_code", "workshop_name", "employer_name", "address",
            "list_number", "list_description", "dsk_kind", "dsk_rate",
            "dsk_prate", "dsk_bimh", "mon_pym",
        ]


@login_required
@require_http_methods(["GET", "POST"])
def workshop_profile_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = module_disabled_response(request, business, "payroll")
    if closed is not None:
        return closed
    profile = WorkshopProfile.objects.filter(business=business).first()
    form = WorkshopProfileForm(request.POST or None, instance=profile, unit=business.display_currency)
    if request.method == "POST" and form.is_valid():
        profile = form.save(commit=False)
        profile.business = business
        profile.save()
        messages.success(request, "پروفایل کارگاه ذخیره شد.")
        return redirect("payroll:run_list")
    return render(request, "payroll/workshop_profile.html", {"form": form})


class PayrollParameterForm(HesabbModelForm):
    class Meta:
        model = PayrollParameter
        # tax_brackets stays out of the form: it is the annual budget-law
        # ladder divided by 12 (docs/payroll-decision.md), set per year.
        fields = [
            "min_daily_wage_rial", "housing_monthly_rial",
            "housing_insurable_monthly_rial", "bon_monthly_rial",
            "consumable_allowance_monthly_rial", "married_monthly_rial",
            "seniority_daily_rial", "seniority_monthly_rial",
            "child_monthly_rial", "employee_insurance_percent",
            "employer_insurance_percent", "unemployment_percent",
            "insurance_cap_multiple", "employer_insurance_exempt",
            "overtime_percent", "night_percent", "holiday_percent",
            "monthly_hours_divisor", "eid_days", "eid_cap_days",
            "eid_tax_exempt_rial", "eid_excess_insurable",
            "annual_paid_leave_days", "sick_paid_percent",
            "shift_morning_evening_percent",
            "shift_morning_evening_night_percent", "shift_day_night_percent",
            "severance_days_per_year", "severance_includes_fixed_allowances",
            "severance_requires_one_year", "severance_tax_exempt",
            "severance_insurable", "leave_carryover_max_days",
            "leave_buyout_tax_exempt", "leave_buyout_insurable",
        ]


@login_required
@require_http_methods(["GET", "POST"])
def parameter_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = module_disabled_response(request, business, "payroll")
    if closed is not None:
        return closed
    try:
        year = int(request.POST.get("year") or request.GET.get("year") or 0)
    except ValueError:
        year = 0
    if not year:
        year = gregorian_to_jalali(today_tehran()).year
    from apps.payroll.models import PayrollParameter
    from apps.payroll.services import DEFAULTS_YEAR

    from apps.payroll.models import DEFAULT_TAX_BRACKETS

    is_new = not PayrollParameter.objects.filter(business=business, year=year).exists()
    if is_new and year != DEFAULTS_YEAR:
        # Not saved until the user presses «ذخیره»: an unsaved form must not
        # quietly become that year's official figures.
        param = PayrollParameter(business=business, year=year, tax_brackets=DEFAULT_TAX_BRACKETS)
    else:
        param = get_or_create_parameter(business, year, allow_defaults=True)
    if is_new and year != DEFAULTS_YEAR and request.method != "POST":
        messages.warning(
            request,
            f"عددهای این فرم، عددهای مصوب سال {DEFAULTS_YEAR} است؛ پیش از ساخت لیست حقوق سال {year} "
            "آن‌ها را با مصوبهٔ همان سال جایگزین و ذخیره کنید.",
        )
    form = PayrollParameterForm(request.POST or None, instance=param, unit=business.display_currency)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"پارامترهای حقوق سال {year} ذخیره شد.")
        return redirect("payroll:run_list")
    return render(
        request, "payroll/parameter_form.html", {"form": form, "year": year}
    )


@login_required
def run_export_view(request: HttpRequest, run_id: int, kind: str) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = module_disabled_response(request, business, "payroll")
    if closed is not None:
        return closed
    run = get_object_or_404(PayrollRun, pk=run_id, business=business)
    try:
        if kind in ("dsk-kar", "dsk-wor"):
            export = build_dsk_export(run)
            content = export.kar_bytes if kind == "dsk-kar" else export.wor_bytes
            filename = "DSKKAR00.DBF" if kind == "dsk-kar" else "DSKWOR00.DBF"
            response = HttpResponse(content, content_type="application/octet-stream")
        elif kind == "tax-report":
            response = HttpResponse(
                build_tax_report_csv(run), content_type="text/csv; charset=utf-8"
            )
            filename = f"salary-tax-report-{run.year}-{run.month:02d}.csv"
        else:
            return HttpResponse(status=404)
    except ValidationError as exc:
        messages.error(request, "؛ ".join(exc.messages))
        return redirect("payroll:run_detail", run_id=run.pk)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response

"""Core views: login, logout, business selector, dashboard, settings, and read-only audit list."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from apps.core.auth_security import (
    audit_login_failure,
    audit_login_success,
    login_is_locked,
    revoke_user_sessions,
)
from django.contrib.staticfiles import finders
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.core.context_processors import (
    ACTIVE_BUSINESS_SESSION_KEY,
    get_request_business,
)
from apps.core.forms import BusinessSettingsForm, HesabbAuthenticationForm
from apps.core.models import AuditEvent, Business, BusinessMembership, SettingChange
from apps.core.permissions import PERMISSION_LABELS, PERM_MANAGE_SETTINGS, PERM_MANAGE_USERS, PERM_VIEW_REPORTS, all_permissions
from apps.core.services import (
    extract_client_ip,
    get_dashboard_data,
    record_audit_event,
    require_business_permission,
    update_business_settings,
)


@require_http_methods(["GET", "POST"])
def login_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("core:dashboard")

    form = HesabbAuthenticationForm(request, data=request.POST or None)
    if request.method == "POST":
        ip_addr = extract_client_ip(request)
        attempted_username = (request.POST.get("username") or "").strip()
        if login_is_locked(attempted_username, ip_addr):
            audit_login_failure(attempted_username, ip_addr, locked=True)
            # Locked already: do NOT validate the bound form. Rendering
            # form.non_field_errors would run AuthenticationForm.clean()
            # (a credential check) and show the invalid-login error next
            # to the lockout message — even when the password was right.
            # An unbound form renders no errors and triggers no
            # authentication; the message travels as template context
            # because the guest layout has no messages block (base.html
            # renders messages only when authenticated). (CodeRabbit PR #3.)
            return render(
                request,
                "core/login.html",
                {
                    "form": HesabbAuthenticationForm(request),
                    "lockout_message": "تلاش‌های ورود بیش از حد بوده است؛ ۱۵ دقیقه دیگر دوباره تلاش کنید.",
                },
            )
        elif form.is_valid():
            user = form.get_user()
            auth_login(request, user)
            audit_login_success(user, ip_addr)
            next_url = request.POST.get("next") or request.GET.get("next")
            from django.utils.http import url_has_allowed_host_and_scheme

            if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                next_url = None
            return redirect(next_url or "core:dashboard")
        else:
            audit_login_failure(attempted_username, ip_addr)
            if login_is_locked(attempted_username, ip_addr):
                form.add_error(None, "تلاش‌های ورود بیش از حد بوده است؛ ۱۵ دقیقه دیگر دوباره تلاش کنید.")

    return render(request, "core/login.html", {"form": form})


@login_required
@require_POST
def logout_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    record_audit_event(
        event_type="logout",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=request.user,
        resource_type="User",
        resource_id=str(request.user.pk),
        ip_address=extract_client_ip(request),
    )
    auth_logout(request)
    return redirect("core:login")


@login_required
@require_GET
def session_security_view(request: HttpRequest) -> HttpResponse:
    """«کاربران و دسترسی‌ها» (Fix-26): business users with role and last login; sign-out from all devices."""
    from apps.core.listing import fa_date, section
    from apps.core.services import has_business_permission

    business, _ = get_request_business(request)
    can_manage = business is not None and has_business_permission(request.user, business, "manage_users")
    members = []
    if can_manage:
        for m in (
            BusinessMembership.objects.filter(business=business)
            .select_related("user", "role")
            .order_by("-is_active", "user__username")
        ):
            u = m.user
            members.append(
                {
                    "membership_id": m.pk,
                    "role_code": m.role.code,
                    "display_name": u.display_name or "",
                    "extra": set(m.extra_permissions or []),
                    "revoked": set(m.revoked_permissions or []),
                    "allowed_fa": {int(x) for x in (m.allowed_financial_account_ids or []) if str(x).isdigit()},
                    "allowed_wh": {int(x) for x in (m.allowed_warehouse_ids or []) if str(x).isdigit()},
                    "can_change_sale_price": m.can_change_sale_price,
                    "id": u.pk,
                    "name": u.display_name or u.get_full_name() or u.username,
                    "username": u.username,
                    "role": m.role.title,
                    "last_login": fa_date(u.last_login) if u.last_login else "هنوز وارد نشده",
                    "is_active": m.is_active and u.is_active,
                    "is_me": u.pk == request.user.pk,
                }
            )
    return render(
        request,
        "core/session_security.html",
        {
            "business": business,
            "members": members,
            "can_manage": can_manage,
            "section": section("settings"),
            "role_choices": ROLE_CHOICES_FA,
            "perm_choices": [(code, PERMISSION_LABELS.get(code, code)) for code in all_permissions()],
            **_limit_choices(business if can_manage else None),
        },
    )


def _limit_choices(business) -> dict:
    """Batch 5-B: boxes / bank accounts and warehouses a member can be limited to."""
    if business is None:
        return {"fa_choices": [], "wh_choices": []}
    from apps.inventory.models import Warehouse
    from apps.treasury.models import FinancialAccount

    return {
        "fa_choices": list(FinancialAccount.objects.filter(business=business, is_active=True).order_by("account_type", "name")),
        "wh_choices": list(Warehouse.objects.filter(business=business).order_by("id")),
    }


ROLE_CHOICES_FA = [
    ("manager", "مدیر — همه‌چیز"),
    ("accountant", "حسابدار — ثبت، حذف، گزارش و سود"),
    ("operator", "اپراتور — فاکتور، دریافت و پرداخت"),
    ("viewer", "فقط مشاهده"),
]


def _member_form_error(request: HttpRequest, exc: Exception) -> None:
    msg = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
    messages.error(request, msg)


@login_required
@require_POST
def member_create_view(request: HttpRequest) -> HttpResponse:
    from apps.core.users import create_member

    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    try:
        m = create_member(
            business=business, actor=request.user, mobile=request.POST.get("mobile", ""),
            name=request.POST.get("name", ""), role_code=request.POST.get("role", ""),
            password=request.POST.get("password", ""), ip_address=extract_client_ip(request),
        )
        messages.success(request, f"«{m.user.display_name or m.user.username}» به کاربران اضافه شد. نام کاربری: {m.user.username}")
    except ValidationError as exc:
        _member_form_error(request, exc)
    return redirect("core:session_security")


@login_required
@require_POST
def member_update_view(request: HttpRequest, membership_id: int) -> HttpResponse:
    from apps.core.users import set_member_password, update_member

    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    membership = BusinessMembership.objects.filter(pk=membership_id, business=business).select_related("user", "role").first()
    if membership is None:
        return HttpResponseBadRequest("کاربر پیدا نشد.")
    ip = extract_client_ip(request)
    try:
        if request.POST.get("action") == "password":
            set_member_password(business=business, actor=request.user, membership=membership,
                                password=request.POST.get("password", ""), ip_address=ip)
            messages.success(request, "رمز تازه ثبت شد.")
        else:
            update_member(
                business=business, actor=request.user, membership=membership,
                name=request.POST.get("name", ""), role_code=request.POST.get("role", ""),
                is_active=request.POST.get("is_active") == "on",
                extra_permissions=request.POST.getlist("extra"),
                revoked_permissions=request.POST.getlist("revoked"), ip_address=ip,
                limits={
                    "financial_accounts": request.POST.getlist("allowed_fa"),
                    "warehouses": request.POST.getlist("allowed_wh"),
                    "change_sale_price": request.POST.get("change_sale_price") == "on",
                } if request.POST.get("limits_form") == "1" else None,
            )
            messages.success(request, "تغییرات کاربر ثبت شد.")
    except ValidationError as exc:
        _member_form_error(request, exc)
    return redirect("core:session_security")


@login_required
@require_POST
def revoke_sessions_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    raw_target_id = (request.POST.get("user_id") or "").strip()
    target = request.user
    if raw_target_id and (not raw_target_id.isdecimal() or raw_target_id != str(request.user.pk)):
        if business is None:
            return HttpResponseBadRequest("کسب‌وکار فعال مشخص نیست.")
        require_business_permission(
            request.user,
            business,
            "manage_users",
            resource_type="UserSession",
            resource_id=raw_target_id,
            ip_address=extract_client_ip(request),
            action_label="revoke_user_sessions",
        )
        target_membership = BusinessMembership.objects.filter(
            business=business, user_id=raw_target_id, is_active=True
        ).select_related("user").first()
        target = target_membership.user if target_membership else None
        if target is None:
            return HttpResponseBadRequest("کاربر فعال این کسب‌وکار یافت نشد.")
    revoked = revoke_user_sessions(target)
    record_audit_event(
        event_type="sessions_revoked",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=request.user,
        resource_type="User",
        resource_id=str(target.pk),
        details={"revoked_session_count": revoked, "self_service": target.pk == request.user.pk},
        ip_address=extract_client_ip(request),
    )
    if target.pk == request.user.pk:
        auth_logout(request)
        messages.success(request, "همه نشست‌های شما لغو شدند.")
        return redirect("core:login")
    messages.success(request, f"«{target}» از همهٔ دستگاه‌ها خارج شد.")
    return redirect("core:session_security")


def _top_debtors(business, limit: int = 5) -> list[dict]:
    """Batch 4: the people who owe the business most (single person balance, see previews)."""
    from apps.commerce.models import Party
    from apps.commerce.previews import party_balances
    from apps.core.listing import fa_money

    parties = {p.id: p for p in Party.objects.filter(business=business, is_system=False)}
    bal = party_balances(business, list(parties))
    rows = sorted(((v, pid) for pid, v in bal.items() if v > 0), reverse=True)[:limit]
    return [{"id": pid, "name": parties[pid].name, "amount": fa_money(v, business.display_currency)} for v, pid in rows]


@require_GET
def service_worker_view(request: HttpRequest) -> HttpResponse:
    """Serve the service worker from the root so its scope covers the app.

    A worker under /static/ can only control /static/ pages, which made
    the old registration useless for the app shell. The worker itself
    caches static assets only (see static/sw.js).
    """
    path = finders.find("sw.js")
    if not path:
        raise Http404
    response = FileResponse(open(path, "rb"), content_type="application/javascript")
    response["Service-Worker-Allowed"] = "/"
    response["Cache-Control"] = "no-cache"
    return response


@require_GET
def offline_view(request: HttpRequest) -> HttpResponse:
    """Static offline fallback precached by the service worker (no user data)."""
    return render(request, "offline.html")


@login_required
@require_GET
def dashboard_view(request: HttpRequest) -> HttpResponse:
    business, membership = get_request_business(request)
    perms = membership.effective_permissions() if membership else set()
    if request.user.is_superuser and membership is None:
        from apps.core.permissions import ALL_PERMISSIONS

        perms = set(ALL_PERMISSIONS)
    dash_data = get_dashboard_data(business, request.user, perms) if business is not None else {}
    if business is not None and "view_reports" in perms:
        dash_data["top_debtors"] = _top_debtors(business)
        from apps.inventory.low_stock import low_stock_items  # batch 5-C

        dash_data["low_stock"] = low_stock_items(business)
    if business is not None and getattr(business, "work_management_enabled", False):
        from apps.core.types import today_tehran as _today
        from apps.workmgmt.services import today_plans

        dash_data["today_work_plans"] = list(today_plans(request.user, business, _today()))
    if business is not None and "post_document" in perms:
        from apps.core.reminders import due_reminders
        from apps.core.types import today_tehran

        dash_data["due_reminders"] = due_reminders(business, today_tehran())
    # Phase 1 UI redesign: hide alerts the user dismissed (and prune stale
    # dismissals whose condition cleared or changed — design §4.4).
    if business is not None:
        from apps.core.dashboard_alerts import filter_visible_alerts

        filtered = filter_visible_alerts(
            business=business,
            user=request.user,
            kpis=dash_data.get("kpis"),
            due_reminders=dash_data.get("due_reminders"),
            low_stock=dash_data.get("low_stock"),
        )
        dash_data["kpis"] = filtered["kpis"]
        dash_data["due_reminders"] = filtered["due_reminders"]
        dash_data["low_stock"] = filtered["low_stock"]
        from apps.core.dashboard_alerts import current_aggregate_signatures

        dash_data["alert_signatures"] = current_aggregate_signatures(filtered["kpis"])
    return render(
        request,
        "core/dashboard.html",
        {
            "business": business,
            "membership": membership,
            **dash_data,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def business_select_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_superuser:
        businesses = Business.objects.filter(is_active=True).order_by("name")
    else:
        biz_ids = BusinessMembership.objects.filter(
            user=request.user, is_active=True, business__is_active=True
        ).values_list("business_id", flat=True)
        businesses = Business.objects.filter(id__in=biz_ids).order_by("name")

    if request.method == "POST" and request.POST.get("action") == "create":
        # Phase 3 (B-06): create a new business from the UI.
        from apps.core.business_create import create_business

        try:
            new_business = create_business(
                actor=request.user,
                name=request.POST.get("name", ""),
                ip_address=extract_client_ip(request),
            )
        except ValidationError as exc:
            messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
            return redirect("core:business_select")
        request.session[ACTIVE_BUSINESS_SESSION_KEY] = new_business.id
        messages.success(request, f"کسب‌وکار «{new_business.name}» ساخته شد و فعال است.")
        return redirect("core:dashboard")

    if request.method == "POST":
        raw_id = request.POST.get("business_id", "")
        if not raw_id.isdigit():
            return HttpResponseBadRequest("شناسه کسب‌وکار نامعتبر است.")
        target = businesses.filter(pk=int(raw_id)).first()
        if target is None:
            record_audit_event(
                event_type="business_switch_denied",
                status=AuditEvent.STATUS_REJECTED,
                actor=request.user,
                resource_type="Business",
                resource_id=raw_id,
                ip_address=extract_client_ip(request),
            )
            raise PermissionDenied("دسترسی به این کسب‌وکار مجاز نیست.")
        request.session[ACTIVE_BUSINESS_SESSION_KEY] = target.id
        messages.success(request, f"کسب‌وکار فعال به «{target.name}» تغییر یافت.")
        return redirect("core:dashboard")

    return render(
        request,
        "core/business_select.html",
        {"businesses": businesses},
    )


@login_required
@require_http_methods(["GET", "POST"])
def business_settings_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip_addr = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_MANAGE_SETTINGS,
        resource_type="Business",
        resource_id=str(business.pk),
        ip_address=ip_addr,
        action_label="access_business_settings",
    )

    if request.method == "POST":
        form = BusinessSettingsForm(request.POST)
        if form.is_valid():
            try:
                changes = update_business_settings(
                    business=business,
                    actor=request.user,
                    updates=form.to_updates_dict(),
                    reason=form.cleaned_data["reason"],
                    ip_address=ip_addr,
                )
            except ValidationError as exc:
                form.add_error(None, exc.message if hasattr(exc, "message") else str(exc))
            else:
                if changes:
                    messages.success(request, "تنظیمات با موفقیت ثبت و در تاریخچه ذخیره شد.")
                else:
                    messages.info(request, "هیچ تغییری در مقادیر تنظیمات وجود نداشت.")
                form = BusinessSettingsForm(
                    initial=BusinessSettingsForm.initial_from_business(business)
                )
    else:
        form = BusinessSettingsForm(
            initial=BusinessSettingsForm.initial_from_business(business)
        )

    from apps.core.listing import paginate_list

    history_qs = SettingChange.objects.filter(business=business).select_related("actor").order_by("-id")
    history, pagination = paginate_list(request, history_qs)
    from apps.core.services import setting_display

    for item in history:
        item.setting_label, item.old_display = setting_display(item.setting_key, item.old_value)
        _, item.new_display = setting_display(item.setting_key, item.new_value)
    from apps.core.modules import module_enabled, registered_modules

    module_rows = [
        {"id": m.id, "label": m.label, "enabled": module_enabled(business, m.id)}
        for m in registered_modules()
        if m.can_disable
    ]
    return render(
        request,
        "core/settings.html",
        {
            "business": business,
            "form": form,
            "history": history,
            "pagination": pagination,
            "module_rows": module_rows,
        },
    )


@login_required
@require_POST
def business_mode_view(request: HttpRequest) -> HttpResponse:
    """«تسویهٔ خودکار», VAT/modian and module switches, recorded like other settings."""
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    from apps.core.modules import registered_modules

    modules = dict(business.modules or {})
    for m in registered_modules():
        if m.can_disable:
            conf = modules.get(m.id) if isinstance(modules.get(m.id), dict) else {}
            modules[m.id] = {**conf, "enabled": request.POST.get(f"module_{m.id}") == "on"}
    updates = {
        "auto_settle": request.POST.get("auto_settle") == "on",
        "vat_enabled": request.POST.get("vat_enabled") == "on",
        "modian_enabled": request.POST.get("modian_enabled") == "on",
        "modian_certificate_declared": request.POST.get("modian_certificate_declared") == "on",
        "payroll_enabled": request.POST.get("module_payroll") == "on",
        "production_enabled": request.POST.get("module_production") == "on",
        "work_management_enabled": request.POST.get("module_work_management") == "on",
        "ai_assistant_enabled": request.POST.get("module_ai_assistant") == "on",
        "modules": modules,
    }
    try:
        changes = update_business_settings(
            business=business,
            actor=request.user,
            updates=updates,
            reason="تغییر نمای برنامه از صفحهٔ تنظیمات",
            ip_address=extract_client_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
    else:
        messages.success(request, "نمای برنامه ذخیره شد." if changes else "تغییری نبود.")
    return redirect("core:settings")


@login_required
@require_GET
def audit_list_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    require_business_permission(
        request.user,
        business,
        PERM_MANAGE_USERS,
        resource_type="AuditEvent",
        ip_address=extract_client_ip(request),
        action_label="view_audit_log",
    )

    events = AuditEvent.objects.filter(business=business).select_related("actor")
    status_filter = (request.GET.get("status") or "").strip()
    event_type_filter = (request.GET.get("event_type") or "").strip()
    if status_filter in {AuditEvent.STATUS_SUCCESS, AuditEvent.STATUS_REJECTED}:
        events = events.filter(status=status_filter)
    if event_type_filter:
        events = events.filter(event_type__icontains=event_type_filter)

    from apps.core.listing import audit_event_label, fa_date, paginate_list, section, status_badge

    page_obj, pagination = paginate_list(request, events.order_by("-id"))
    events = list(page_obj.object_list)
    records = [
        {
            "title": audit_event_label(ev.event_type),
            # Review 2026-12-14 (Gemini G-4): show the event's own Persian message when it has one.
            "meta": " · ".join(x for x in (
                str(ev.actor) if ev.actor else "",
                str((ev.details or {}).get("message", ""))[:200] if isinstance(ev.details, dict) else "",
                ev.event_type,
            ) if x),
            "date": fa_date(ev.created_at),
            "badge": status_badge("negative", "رد شد") if ev.status == AuditEvent.STATUS_REJECTED else status_badge("posted", "انجام شد"),
            "cells": [fa_date(ev.created_at), str(ev.actor) if ev.actor else "—", audit_event_label(ev.event_type), ev.event_type],
        }
        for ev in events
    ]
    context = {
        "business": business,
        "events": events,
        "records": records,
        "list_columns": ["تاریخ", "کاربر", "رویداد", "کد رویداد"],
        "status_filter": status_filter,
        "event_type_filter": event_type_filter,
        "pagination": pagination,
        "section": section("tools"),
    }
    if getattr(request, "htmx", False):
        return render(request, "core/partials/audit_table.html", context)
    return render(request, "core/audit_list.html", context)


def permission_denied_view(request: HttpRequest, exception=None) -> HttpResponse:
    return render(request, "core/403.html", status=403)

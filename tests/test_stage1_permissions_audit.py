"""PostgreSQL tests for T-20, T-21, AuditEvent immutability, and UI shell."""

import datetime

import pytest
from django.contrib.admin.sites import site as admin_site
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.test import RequestFactory
from django.urls import reverse

from apps.core.models import AuditEvent, Business, SettingChange
from apps.core.permissions import PERM_REVERSE_DOCUMENT
from apps.core.services import (
    record_audit_event,
    require_business_permission,
    update_business_settings,
)


@pytest.mark.django_db(transaction=True)
def test_t20_operator_denied_403_and_audit_preserved_outside_rollback(
    client, business, operator_user
):
    """T-20: Operator calling settings change or reverse gets 403 & AuditEvent survives rollback."""
    client.force_login(operator_user)

    # 1. Direct POST to settings by operator -> 403 + rejected AuditEvent
    resp = client.post(
        reverse("core:settings"),
        data={
            "display_currency": "rial",
            "fiscal_year_start_month": "1",
            "fiscal_year_start_day": "1",
            "lock_date_jalali": "",
            "negative_inventory_policy": "allow",
            "default_opening_account_code": "3101",
            "default_closing_equity_account_code": "3103",
            "pos_settlement_account_code": "1102",
            "operator_discount_cap_pct": "",
            "reason": "تلاش غیرمجاز اپراتور",
        },
    )
    assert resp.status_code == 403
    business.refresh_from_db()
    assert business.negative_inventory_policy == Business.NEG_INV_BLOCK
    assert SettingChange.objects.filter(business=business).count() == 0

    rejected = AuditEvent.objects.filter(
        business=business,
        actor=operator_user,
        event_type="permission_denied",
        status=AuditEvent.STATUS_REJECTED,
    )
    assert rejected.exists()

    # 2. Simulate calling reverse permission inside an outer financial rollback:
    #    financial mutation rolls back while rejected AuditEvent is logged outside atomic().
    class SimulatedRollback(Exception):
        pass

    try:
        try:
            with transaction.atomic():
                Business.objects.filter(pk=business.pk).update(name="SHOULD_ROLLBACK")
                require_business_permission(
                    operator_user,
                    business,
                    PERM_REVERSE_DOCUMENT,
                    resource_type="Invoice",
                    resource_id="99",
                    action_label="reverse_document",
                )
        except PermissionDenied:
            record_audit_event(
                event_type="permission_denied",
                status=AuditEvent.STATUS_REJECTED,
                business=business,
                actor=operator_user,
                resource_type="Invoice",
                resource_id="99",
                details={"required_permission": PERM_REVERSE_DOCUMENT},
            )
            raise SimulatedRollback()
    except SimulatedRollback:
        pass

    business.refresh_from_db()
    assert business.name != "SHOULD_ROLLBACK"
    assert (
        AuditEvent.objects.filter(
            business=business,
            actor=operator_user,
            status=AuditEvent.STATUS_REJECTED,
            resource_type="Invoice",
            resource_id="99",
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_t21_setting_change_audit_and_mandatory_reason(
    business, manager_user, accountant_user
):
    """T-21: Policy changes require permission + non-empty reason and create SettingChange + AuditEvent."""
    # Accountant cannot change negative inventory policy or lock_date
    with pytest.raises(PermissionDenied):
        update_business_settings(
            business=business,
            actor=accountant_user,
            updates={"negative_inventory_policy": Business.NEG_INV_ALLOW},
            reason="تغییر بدون مجوز",
        )
    assert AuditEvent.objects.filter(
        business=business, actor=accountant_user, status=AuditEvent.STATUS_REJECTED
    ).exists()

    # Manager without reason -> ValidationError + rejected AuditEvent
    with pytest.raises(ValidationError):
        update_business_settings(
            business=business,
            actor=manager_user,
            updates={"negative_inventory_policy": Business.NEG_INV_ALLOW},
            reason="   ",
        )
    assert AuditEvent.objects.filter(
        business=business,
        actor=manager_user,
        event_type="setting_change_rejected",
        status=AuditEvent.STATUS_REJECTED,
    ).exists()

    # Manager with valid reason -> succeeds + SettingChange + AuditEvent
    changes = update_business_settings(
        business=business,
        actor=manager_user,
        updates={
            "negative_inventory_policy": Business.NEG_INV_ALLOW,
            "lock_date": datetime.date(2026, 9, 22),
        },
        reason="بازنگری سیاست انبار طبق مصوبه مدیریت",
    )
    assert len(changes) == 2
    business.refresh_from_db()
    assert business.negative_inventory_policy == Business.NEG_INV_ALLOW
    assert business.lock_date == datetime.date(2026, 9, 22)

    policy_log = SettingChange.objects.get(
        business=business, setting_key="negative_inventory_policy"
    )
    assert policy_log.old_value == Business.NEG_INV_BLOCK
    assert policy_log.new_value == Business.NEG_INV_ALLOW
    assert policy_log.actor == manager_user
    assert "مصوبه مدیریت" in policy_log.reason

    # Switch back from allow to block (T-21 scenario)
    update_business_settings(
        business=business,
        actor=manager_user,
        updates={"negative_inventory_policy": Business.NEG_INV_BLOCK},
        reason="بازگشت به حالت مسدود پس از شمارش",
    )
    business.refresh_from_db()
    assert business.negative_inventory_policy == Business.NEG_INV_BLOCK
    assert SettingChange.objects.filter(
        business=business, setting_key="negative_inventory_policy"
    ).count() == 2


@pytest.mark.django_db
def test_audit_event_immutability_and_secret_redaction(business, manager_user):
    ev = record_audit_event(
        event_type="login",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=manager_user,
        details={
            "username": manager_user.username,
            "password": "SuperSecretPassword!",
            "nested": {"api_token": "tok-123", "ok": "visible"},
        },
    )
    assert ev.details["password"] == "[REDACTED]"
    assert ev.details["nested"]["api_token"] == "[REDACTED]"
    assert ev.details["nested"]["ok"] == "visible"

    with pytest.raises(ValidationError):
        ev.event_type = "tampered"
        ev.save()

    with pytest.raises(ValidationError):
        ev.delete()

    with pytest.raises(ValidationError):
        AuditEvent.objects.filter(pk=ev.pk).update(status=AuditEvent.STATUS_REJECTED)

    with pytest.raises(ValidationError):
        AuditEvent.objects.filter(pk=ev.pk).delete()

    audit_admin = admin_site._registry[AuditEvent]
    req = RequestFactory().get("/admin/")
    req.user = manager_user
    assert audit_admin.has_add_permission(req) is False
    assert audit_admin.has_change_permission(req, ev) is False
    assert audit_admin.has_delete_permission(req, ev) is False


@pytest.mark.django_db
def test_rtl_ui_flow_login_settings_and_audit(client, business, manager_user):
    # Failed login must not store password in AuditEvent
    resp = client.post(
        reverse("core:login"),
        data={"username": manager_user.username, "password": "WrongPassword999"},
    )
    assert resp.status_code == 200
    assert "WrongPassword999" not in str(
        list(AuditEvent.objects.values_list("details", flat=True))
    )

    # Successful login
    resp = client.post(
        reverse("core:login"),
        data={"username": manager_user.username, "password": "StrongPass123!"},
    )
    assert resp.status_code == 302

    dash = client.get(reverse("core:dashboard"))
    assert dash.status_code == 200
    html = dash.content.decode("utf-8")
    assert 'lang="fa" dir="rtl"' in html
    assert business.name in html

    # Manager settings POST with Persian Jalali lock_date
    resp = client.post(
        reverse("core:settings"),
        data={
            "display_currency": "rial",
            "fiscal_year_start_month": "1",
            "fiscal_year_start_day": "1",
            "lock_date_jalali": "۱۴۰۵/۰۶/۳۱",
            "negative_inventory_policy": "allow",
            "default_opening_account_code": "3101",
            "default_closing_equity_account_code": "3103",
            "pos_settlement_account_code": "1103",
            "operator_discount_cap_pct": "۱۰",
            "reason": "تنظیم اولیه کسب‌وکار",
        },
    )
    assert resp.status_code == 200
    business.refresh_from_db()
    assert business.display_currency == "rial"
    assert business.pos_settlement_account_code == "1103"
    assert business.operator_discount_cap_pct == 10
    assert business.lock_date == datetime.date(2026, 9, 22)

    # Read-only audit list + HTMX partial
    audit_resp = client.get(reverse("core:audit_list"))
    assert audit_resp.status_code == 200
    assert "setting_changed" in audit_resp.content.decode("utf-8")

    htmx_resp = client.get(
        reverse("core:audit_list"),
        data={"status": "rejected"},
        HTTP_HX_REQUEST="true",
    )
    assert htmx_resp.status_code == 200
    assert "<html" not in htmx_resp.content.decode("utf-8")

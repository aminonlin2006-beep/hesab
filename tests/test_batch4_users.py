"""Batch 4-a: users page — add, edit role and single permissions, deactivate, password, last manager."""
from __future__ import annotations

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env


@pytest.mark.django_db
def test_add_edit_password_and_last_manager(client, manager_user):
    from apps.core.models import BusinessMembership

    biz, *_rest = _cash_env(manager_user)
    client.force_login(manager_user)
    page = client.get(reverse("core:session_security")).content.decode()
    assert "+ کاربر جدید" in page and "ویرایش کاربر" in page

    resp = client.post(reverse("core:member_create"), {
        "name": "علی فروشنده", "mobile": "۰۹۱۲۳۴۵۶۷۸۹", "password": "Hesabb-Strong-2026", "role": "operator",
    })
    assert resp.status_code == 302
    member = BusinessMembership.objects.get(business=biz, user__username="09123456789")
    assert member.role.code == "operator" and member.user.check_password("Hesabb-Strong-2026")
    assert member.user.display_name == "علی فروشنده"

    # the same mobile twice is refused
    client.post(reverse("core:member_create"), {"name": "تکراری", "mobile": "09123456789", "password": "Hesabb-Strong-2026", "role": "viewer"})
    assert BusinessMembership.objects.filter(business=biz, user__username="09123456789").count() == 1

    # edit: one extra permission, one taken away, switched off
    resp = client.post(reverse("core:member_update", args=[member.id]), {
        "name": "علی", "role": "operator", "extra": ["view_profit_cost"], "revoked": ["apply_discount"],
    })
    assert resp.status_code == 302
    member.refresh_from_db()
    assert not member.is_active and member.extra_permissions == ["view_profit_cost"]
    assert member.revoked_permissions == ["apply_discount"] and member.user.display_name == "علی"
    assert member.effective_permissions() == set()  # inactive: nothing

    resp = client.post(reverse("core:member_update", args=[member.id]), {"action": "password", "password": "Another-Strong-77"})
    member.user.refresh_from_db()
    assert member.user.check_password("Another-Strong-77")

    # the only manager can neither demote nor switch off himself
    me = BusinessMembership.objects.get(business=biz, user=manager_user)
    client.post(reverse("core:member_update", args=[me.id]), {"name": "", "role": "viewer", "is_active": "on"})
    me.refresh_from_db()
    assert me.role.code == "manager" and me.is_active


@pytest.mark.django_db
def test_operator_cannot_manage_users(client, manager_user):
    from apps.core.models import BusinessMembership
    from apps.core.users import create_member

    biz, *_rest = _cash_env(manager_user)
    op = create_member(business=biz, actor=manager_user, mobile="09350000000", name="اپراتور",
                       role_code="operator", password="Hesabb-Strong-2026")
    client.force_login(op.user)
    resp = client.post(reverse("core:member_create"), {"name": "x", "mobile": "09350000001", "password": "Hesabb-Strong-2026", "role": "manager"})
    assert resp.status_code == 403
    assert not BusinessMembership.objects.filter(user__username="09350000001").exists()

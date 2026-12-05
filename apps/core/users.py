"""Batch 4: managing the people who use a business (add, edit role/permissions, deactivate, password).

Every change needs PERM_MANAGE_USERS and is written to the audit log. The username is the mobile
number. A mobile that already has an account (e.g. works for another business) is simply added to
this business with its own password unchanged. The last active manager can never be removed or
demoted, so nobody is locked out of the business.
"""
from __future__ import annotations

import re

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.core.models import AuditEvent, BusinessMembership, Role, User
from apps.core.permissions import PERM_MANAGE_USERS, ROLE_MANAGER, all_permissions
from apps.core.services import record_audit_event, require_business_permission
from apps.core.types import normalize_digits


def normalize_mobile(raw: str) -> str:
    digits = re.sub(r"\D", "", normalize_digits(raw or ""))
    if digits.startswith("98") and len(digits) == 12:
        digits = "0" + digits[2:]
    if digits.startswith("9") and len(digits) == 10:
        digits = "0" + digits
    if not re.fullmatch(r"09\d{9}", digits):
        raise ValidationError("شمارهٔ موبایل باید ۱۱ رقم و با ۰۹ شروع شود.")
    return digits


def _check_password(password: str, user: User | None = None) -> None:
    if not password or len(password) < 8:
        raise ValidationError("رمز باید دست‌کم ۸ نویسه باشد.")
    try:
        validate_password(password, user)
    except ValidationError as exc:
        raise ValidationError(" ".join(exc.messages)) from exc


def _role(code: str) -> Role:
    roles = Role.ensure_defaults()
    if code not in roles:
        raise ValidationError("نقش نامعتبر است.")
    return roles[code]


def _active_managers(business, exclude_membership_id: int | None = None) -> int:
    qs = BusinessMembership.objects.filter(
        business=business, is_active=True, user__is_active=True, role__code=ROLE_MANAGER
    )
    if exclude_membership_id:
        qs = qs.exclude(pk=exclude_membership_id)
    return qs.count()


def _clean_perms(codes) -> list[str]:
    allowed = set(all_permissions())
    return sorted({c for c in (codes or []) if c in allowed})


def _clean_ids(business, kind: str, raw) -> list[int]:
    """Only ids of this business's own boxes/bank accounts ("fa") or warehouses ("wh")."""
    wanted: set[int] = set()
    for value in raw or []:
        text = normalize_digits(str(value)).strip()
        if text.isdigit():
            wanted.add(int(text))
    if not wanted:
        return []
    if kind == "fa":
        from apps.treasury.models import FinancialAccount as Model
    else:
        from apps.inventory.models import Warehouse as Model
    return sorted(Model.objects.filter(business=business, pk__in=wanted).values_list("pk", flat=True))


def _audit(event: str, business, actor, membership, details: dict, ip_address: str | None) -> None:
    record_audit_event(
        event_type=event,
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=actor,
        resource_type="BusinessMembership",
        resource_id=str(membership.pk),
        details=details,
        ip_address=ip_address,
    )


def create_member(*, business, actor, mobile: str, name: str, role_code: str, password: str = "",
                  ip_address: str | None = None) -> BusinessMembership:
    require_business_permission(actor, business, PERM_MANAGE_USERS, resource_type="BusinessMembership",
                                ip_address=ip_address, action_label="create_member")
    username = normalize_mobile(mobile)
    name = (name or "").strip()[:150]
    if not name:
        raise ValidationError("نام کاربر را بنویسید.")
    role = _role(role_code)
    with transaction.atomic():
        user = User.objects.filter(username=username).first()
        if user is None:
            _check_password(password)
            user = User(username=username, display_name=name, is_active=True)
            user.set_password(password)
            user.save()
        if BusinessMembership.objects.filter(business=business, user=user).exists():
            raise ValidationError("این موبایل قبلاً کاربر همین کسب‌وکار است؛ از فهرست ویرایشش کنید.")
        membership = BusinessMembership.objects.create(business=business, user=user, role=role, is_active=True)
        _audit("member_created", business, actor, membership, {"username": username, "role": role.code}, ip_address)
    return membership


def update_member(*, business, actor, membership: BusinessMembership, name: str, role_code: str,
                  is_active: bool, extra_permissions=(), revoked_permissions=(),
                  ip_address: str | None = None, limits: dict | None = None) -> BusinessMembership:
    """limits (batch 5-B, optional): {"financial_accounts": [ids], "warehouses": [ids], "change_sale_price": bool}."""
    require_business_permission(actor, business, PERM_MANAGE_USERS, resource_type="BusinessMembership",
                                resource_id=str(membership.pk), ip_address=ip_address, action_label="update_member")
    role = _role(role_code)
    with transaction.atomic():
        locked = BusinessMembership.objects.select_for_update().select_related("user", "role").get(pk=membership.pk)
        if locked.business_id != business.pk:
            raise ValidationError("این کاربر عضو کسب‌وکار فعال نیست.")
        stays_manager = is_active and role.code == ROLE_MANAGER
        if locked.role.code == ROLE_MANAGER and locked.is_active and not stays_manager \
                and _active_managers(business, exclude_membership_id=locked.pk) == 0:
            raise ValidationError("این تنها مدیر فعال است؛ اول کاربر دیگری را مدیر کنید.")
        if locked.user_id == actor.pk and not is_active:
            raise ValidationError("نمی‌توانید خودتان را غیرفعال کنید.")
        before = {"role": locked.role.code, "is_active": locked.is_active,
                  "extra": locked.extra_permissions, "revoked": locked.revoked_permissions}
        locked.role = role
        locked.is_active = bool(is_active)
        locked.extra_permissions = _clean_perms(extra_permissions)
        locked.revoked_permissions = _clean_perms(revoked_permissions)
        fields = ["role", "is_active", "extra_permissions", "revoked_permissions"]
        if limits is not None:
            before["limits"] = {"fa": locked.allowed_financial_account_ids, "wh": locked.allowed_warehouse_ids,
                                "price": locked.can_change_sale_price}
            locked.allowed_financial_account_ids = _clean_ids(business, "fa", limits.get("financial_accounts"))
            locked.allowed_warehouse_ids = _clean_ids(business, "wh", limits.get("warehouses"))
            locked.can_change_sale_price = bool(limits.get("change_sale_price", True))
            fields += ["allowed_financial_account_ids", "allowed_warehouse_ids", "can_change_sale_price"]
        locked.save(update_fields=fields)
        new_name = (name or "").strip()[:150]
        if new_name and new_name != locked.user.display_name:
            locked.user.display_name = new_name
            locked.user.save(update_fields=["display_name"])
        _audit("member_updated", business, actor, locked, {
            "before": before,
            "after": {"role": role.code, "is_active": locked.is_active,
                      "extra": locked.extra_permissions, "revoked": locked.revoked_permissions,
                      "limits": {"fa": locked.allowed_financial_account_ids, "wh": locked.allowed_warehouse_ids,
                                 "price": locked.can_change_sale_price}},
        }, ip_address)
    if not locked.is_active:
        from apps.core.auth_security import revoke_user_sessions

        revoke_user_sessions(locked.user)
    return locked


def set_member_password(*, business, actor, membership: BusinessMembership, password: str,
                        ip_address: str | None = None) -> None:
    require_business_permission(actor, business, PERM_MANAGE_USERS, resource_type="BusinessMembership",
                                resource_id=str(membership.pk), ip_address=ip_address, action_label="set_member_password")
    if membership.business_id != business.pk:
        raise ValidationError("این کاربر عضو کسب‌وکار فعال نیست.")
    user = membership.user
    if user.is_superuser and user.pk != actor.pk:
        raise ValidationError("رمز مدیر فنی سامانه از اینجا عوض نمی‌شود.")
    _check_password(password, user)
    user.set_password(password)
    user.save(update_fields=["password"])
    _audit("member_password_set", business, actor, membership, {"username": user.username}, ip_address)
    if user.pk != actor.pk:
        from apps.core.auth_security import revoke_user_sessions

        revoke_user_sessions(user)

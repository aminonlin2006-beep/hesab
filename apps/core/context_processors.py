"""Template context processors for active business and user permissions."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.http import HttpRequest

from apps.core.models import Business, BusinessMembership
from apps.core.navigation import build_navigation_context
from apps.core.permissions import ALL_PERMISSIONS
from apps.core.types import now_tehran

ACTIVE_BUSINESS_SESSION_KEY = "active_business_id"


def get_request_business(request: HttpRequest) -> tuple[Business | None, BusinessMembership | None]:
    """Resolve the user's active Business and membership from session."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return None, None

    if user.is_superuser:
        biz_qs = Business.objects.filter(is_active=True).order_by("id")
    else:
        biz_ids = BusinessMembership.objects.filter(
            user=user, is_active=True, business__is_active=True
        ).values_list("business_id", flat=True)
        biz_qs = Business.objects.filter(id__in=biz_ids).order_by("id")

    session_biz_id = request.session.get(ACTIVE_BUSINESS_SESSION_KEY)
    business = None
    if session_biz_id:
        business = biz_qs.filter(id=session_biz_id).first()
    if business is None:
        business = biz_qs.first()
        if business is not None:
            request.session[ACTIVE_BUSINESS_SESSION_KEY] = business.id

    if business is None:
        return None, None

    membership = (
        BusinessMembership.objects.select_related("role")
        .filter(user=user, business=business, is_active=True)
        .first()
    )
    return business, membership


def active_business_context(request: HttpRequest) -> dict[str, Any]:
    """Expose active business, membership, and permissions to templates."""
    business, membership = get_request_business(request)
    user = getattr(request, "user", None)

    if user and user.is_authenticated and user.is_superuser and membership is None:
        perms = set(ALL_PERMISSIONS)
    elif membership is not None:
        perms = membership.effective_permissions()
    else:
        perms = set()

    current_view = ""
    resolver = getattr(request, "resolver_match", None)
    if resolver is not None:
        current_view = resolver.view_name or ""

    nav_ctx = build_navigation_context(perms, current_view_name=current_view, current_query=request.GET, business=business) if business is not None else {
        "nav_sections": [],
        "active_nav_section_id": "",
        "active_nav_item_label": "",
        "quick_actions": [],
        "quick_sheet_actions": [],
    }

    return {
        "active_business": business,
        "active_membership": membership,
        "user_permissions": perms,
        "app_version": getattr(settings, "APP_VERSION", "5.0.0-alpha1"),
        # Phase 2 print standard (§4.3): every print footer shows when the
        # document was generated («تهیه‌شده در <Jalali date + time>» via
        # the fa_jalali_datetime filter). Cheap (one now() call) and
        # present on every rendered page, standalone print views included.
        "printed_at": now_tehran(),
        **nav_ctx,
    }

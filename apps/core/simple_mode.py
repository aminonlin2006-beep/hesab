"""Server-side lock for advanced pages while the business is in simple mode.

The nav (apps/core/navigation.py) only hides/locks advanced items in the menu;
this module is the server-side half: an advanced view reached by a direct URL
must redirect to Settings with the same lock note the nav shows. The wording is
kept identical to ``navigation.build_navigation_context``'s ``lock_note`` on
purpose; navigation.py is protected, so the string lives in both places —
update both together if it ever changes.
"""

from __future__ import annotations

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect

SIMPLE_MODE_LOCK_NOTE = "با خاموش‌کردن حالت ساده در تنظیمات فعال می‌شود"


def simple_mode_lock_redirect(request: HttpRequest, business) -> HttpResponse | None:
    """Redirect to Settings when the business is in simple mode, else None.

    Call right after the view's permission check: a user without the permission
    still gets the usual PermissionDenied, a user with it gets the lock redirect.
    """
    if business is not None and getattr(business, "simple_mode", False):
        messages.info(request, SIMPLE_MODE_LOCK_NOTE)
        return redirect("core:settings")
    return None

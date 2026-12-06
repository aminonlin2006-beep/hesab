"""Batch 5-C2: Optional business logo upload, removal, and serving for A4 prints."""

from __future__ import annotations

from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_GET, require_POST

from apps.core.context_processors import get_request_business
from apps.core.models import AuditEvent, Business
from apps.core.permissions import PERM_MANAGE_SETTINGS, PERM_VIEW_REPORTS
from apps.core.services import (
    extract_client_ip,
    record_audit_event,
    require_business_permission,
)

ALLOWED_LOGO_EXT = {".jpg", ".jpeg", ".png", ".webp"}
MAX_LOGO_BYTES = 2 * 1024 * 1024


def serve_business_logo(business: Business) -> FileResponse:
    """Return a FileResponse for a business logo, or raise Http404 if absent."""
    if not business.logo:
        raise Http404("لوگو ثبت نشده است.")
    try:
        handle = business.logo.open("rb")
    except FileNotFoundError as exc:
        raise Http404("فایل لوگو پیدا نشد.") from exc
    return FileResponse(handle, as_attachment=False, filename=Path(business.logo.name).name)


@login_required
@require_POST
def business_logo_upload_view(request: HttpRequest) -> HttpResponse:
    """Upload or remove the active business logo from the settings page."""
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_MANAGE_SETTINGS,
        resource_type="Business",
        resource_id=str(business.pk),
        ip_address=ip,
        action_label="update_business_logo",
    )

    if request.POST.get("action") == "remove":
        if business.logo:
            business.logo.delete(save=False)
            business.logo = ""
            business.save(update_fields=["logo", "updated_at"])
            record_audit_event(
                event_type="business_logo_removed",
                status=AuditEvent.STATUS_SUCCESS,
                business=business,
                actor=request.user,
                resource_type="Business",
                resource_id=str(business.pk),
                ip_address=ip,
            )
            messages.success(request, "لوگوی کسب‌وکار حذف شد.")
        return redirect("core:settings")

    upload = request.FILES.get("logo")
    try:
        if upload is None:
            raise ValidationError("فایل لوگو انتخاب نشده است.")
        ext = Path(upload.name).suffix.lower()
        if ext not in ALLOWED_LOGO_EXT:
            raise ValidationError("فقط تصویر با فرمت jpg، png یا webp پذیرفته می‌شود.")
        if upload.size > MAX_LOGO_BYTES:
            raise ValidationError("حجم لوگو نباید بیشتر از ۲ مگابایت باشد.")
        head = upload.read(12)
        upload.seek(0)
        if not (head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8\xff")
                or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")):
            raise ValidationError("فایل انتخاب‌شده تصویر سالم نیست.")
        if business.logo:
            business.logo.delete(save=False)
        business.logo = upload
        business.save(update_fields=["logo", "updated_at"])
        record_audit_event(
            event_type="business_logo_updated",
            status=AuditEvent.STATUS_SUCCESS,
            business=business,
            actor=request.user,
            resource_type="Business",
            resource_id=str(business.pk),
            details={"filename": Path(upload.name).name[:120], "size": upload.size},
            ip_address=ip,
        )
        messages.success(request, "لوگوی کسب‌وکار ذخیره شد.")
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect("core:settings")


@login_required
@require_GET
def business_logo_file_view(request: HttpRequest) -> HttpResponse:
    """Serve the active business logo to authenticated members."""
    business, _ = get_request_business(request)
    if business is None:
        raise PermissionDenied
    require_business_permission(
        request.user,
        business,
        PERM_VIEW_REPORTS,
        resource_type="Business",
        resource_id=str(business.pk),
        ip_address=extract_client_ip(request),
    )
    return serve_business_logo(business)

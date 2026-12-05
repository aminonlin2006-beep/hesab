"""Batch 4: photos / PDFs attached to documents. Owner, accountant or operator uploads from the
document page; files are read only through attachment_file_view (login + business + permission)."""
from __future__ import annotations

from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from apps.core.context_processors import get_request_business
from apps.core.models import AuditEvent, Attachment
from apps.core.permissions import PERM_POST_DOCUMENT, PERM_VIEW_REPORTS
from apps.core.services import extract_client_ip, record_audit_event, require_business_permission

ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".pdf"}
MAX_BYTES = 8 * 1024 * 1024
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic"}


def _doc_exists(business, doc_type: str, doc_id: int) -> bool:
    if doc_type == "invoice":
        from apps.commerce.models import Invoice

        return Invoice.objects.filter(business=business, pk=doc_id).exists()
    if doc_type == "cash_tx":
        from apps.treasury.models import CashTransaction

        return CashTransaction.objects.filter(business=business, pk=doc_id).exists()
    if doc_type == "party_adjustment":
        from apps.treasury.models import PartyAdjustment

        return PartyAdjustment.objects.filter(business=business, pk=doc_id).exists()
    if doc_type == "cheque":
        from apps.treasury.models import Cheque

        return Cheque.objects.filter(business=business, pk=doc_id).exists()
    return False


def attachments_for(business, doc_type: str, doc_id) -> list[Attachment]:
    if business is None or not doc_id:
        return []
    return list(Attachment.objects.filter(business=business, doc_type=doc_type, doc_id=doc_id))


def is_image(att: Attachment) -> bool:
    return Path(att.original_name or att.file.name).suffix.lower() in IMAGE_EXT


def _back(request: HttpRequest) -> str:
    nxt = request.POST.get("next") or "/"
    return nxt if url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}) else "/"


@login_required
@require_POST
def attachment_upload_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    ip = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="Attachment", ip_address=ip)
    doc_type = (request.POST.get("doc_type") or "").strip()
    raw_id = (request.POST.get("doc_id") or "").strip()
    upload = request.FILES.get("file")
    try:
        if not raw_id.isdigit() or not _doc_exists(business, doc_type, int(raw_id)):
            raise ValidationError("سند پیدا نشد.")
        if upload is None:
            raise ValidationError("فایلی انتخاب نشده است.")
        ext = Path(upload.name).suffix.lower()
        if ext not in ALLOWED_EXT:
            raise ValidationError("فقط عکس (jpg، png، webp) یا PDF پیوست می‌شود.")
        if upload.size > MAX_BYTES:
            raise ValidationError("حجم فایل بیشتر از ۸ مگابایت است.")
        att = Attachment.objects.create(
            business=business, doc_type=doc_type, doc_id=int(raw_id), file=upload,
            original_name=Path(upload.name).name[:200], content_type=(upload.content_type or "")[:100],
            size=upload.size, uploaded_by=request.user,
        )
        record_audit_event(event_type="attachment_added", status=AuditEvent.STATUS_SUCCESS, business=business,
                           actor=request.user, resource_type="Attachment", resource_id=str(att.pk),
                           details={"doc_type": doc_type, "doc_id": int(raw_id), "name": att.original_name}, ip_address=ip)
        messages.success(request, "پیوست اضافه شد.")
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect(_back(request))


@login_required
@require_GET
def attachment_file_view(request: HttpRequest, attachment_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        raise PermissionDenied
    require_business_permission(request.user, business, PERM_VIEW_REPORTS, resource_type="Attachment",
                                resource_id=str(attachment_id), ip_address=extract_client_ip(request))
    att = get_object_or_404(Attachment, pk=attachment_id, business=business)
    try:
        handle = att.file.open("rb")
    except FileNotFoundError as exc:
        raise Http404("فایل پیدا نشد.") from exc
    return FileResponse(handle, as_attachment=False, filename=att.original_name or None)


@login_required
@require_POST
def attachment_delete_view(request: HttpRequest, attachment_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    ip = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="Attachment",
                                resource_id=str(attachment_id), ip_address=ip)
    att = get_object_or_404(Attachment, pk=attachment_id, business=business)
    details = {"doc_type": att.doc_type, "doc_id": att.doc_id, "name": att.original_name}
    att.file.delete(save=False)
    att.delete()
    record_audit_event(event_type="attachment_removed", status=AuditEvent.STATUS_SUCCESS, business=business,
                       actor=request.user, resource_type="Attachment", resource_id=str(attachment_id),
                       details=details, ip_address=ip)
    messages.success(request, "پیوست حذف شد.")
    return redirect(_back(request))

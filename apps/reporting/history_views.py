"""Batch 5-C: pages of «ورود سابقهٔ کامل از برنامهٔ دیگر» (see apps.reporting.history_import)."""
from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from apps.core.context_processors import get_request_business
from apps.core.form_inputs import form_error_message
from apps.core.listing import section
from apps.core.permissions import PERM_MANUAL_JOURNAL
from apps.core.services import extract_client_ip, require_business_permission
from apps.reporting.history_import import SHEETS, commit_history, history_template_bytes, stage_history
from apps.reporting.models import ImportBatch

COUNT_LABELS = [
    ("accounts", "صندوق و بانک تازه"),
    ("parties", "شخص تازه (از برگهٔ اشخاص)"),
    ("new_people", "شخص تازه (از سندها)"),
    ("items", "کالا و خدمت تازه"),
    ("invoices", "فاکتور"),
    ("cash", "دریافت و پرداخت"),
    ("cheques", "چک"),
    ("expenses", "هزینه"),
    ("transfers", "انتقال وجه"),
]


@login_required
@require_http_methods(["GET", "POST"])
def history_import_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    ip = extract_client_ip(request)
    require_business_permission(request.user, business, PERM_MANUAL_JOURNAL, resource_type="ImportBatch",
                                ip_address=ip, action_label="view_history_import")
    batch = None
    raw_id = request.GET.get("batch_id") or request.POST.get("batch_id")
    if raw_id and str(raw_id).isdigit():
        batch = get_object_or_404(ImportBatch, pk=int(raw_id), business=business, import_type=ImportBatch.TYPE_HISTORY)
    error_message = ""
    if request.method == "POST":
        try:
            if request.POST.get("action") == "commit" and batch is not None:
                batch = commit_history(batch=batch, actor=request.user, ip_address=ip)
                messages.success(request, "همهٔ سندها ثبت شدند.")
            else:
                upload = request.FILES.get("history_file")
                if upload is None:
                    raise ValidationError("فایل اکسل را انتخاب کنید.")
                batch = stage_history(business=business, file_name=upload.name, file_bytes=upload.read(),
                                      actor=request.user, ip_address=ip)
            return redirect(reverse("reporting:history_import") + f"?batch_id={batch.id}")
        except ValidationError as exc:
            error_message = form_error_message(exc)
    summary = (batch.preview_summary or {}) if batch else {}
    counts = (batch.result_report or {}).get("counts") if batch and batch.status == ImportBatch.STATUS_COMMITTED \
        else summary.get("counts") or {}
    return render(request, "reporting/history_import.html", {
        "business": business,
        "batch": batch,
        "summary": summary,
        "count_rows": [(label, counts.get(key, 0)) for key, label in COUNT_LABELS if counts.get(key)],
        "sheet_titles": [title for title, _c in SHEETS.values()],
        "unit_label": "تومان" if business.display_currency == "toman" else "ریال",
        "error_message": error_message,
        "section": section("settings"),
    })


@login_required
@require_GET
def history_template_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    resp = HttpResponse(history_template_bytes(),
                        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = 'attachment; filename="hesabb-history-sample.xlsx"'
    return resp

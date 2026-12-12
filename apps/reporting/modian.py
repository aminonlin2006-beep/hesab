"""Phase 14: سامانهٔ مؤدیان preparation — queue, export, fake test gateway.

Boundary (docs/modian-prep-decision.md): nothing here talks to the network
and nothing is submitted. The official submission format is NOT guessed;
the export is our own invoice data, labelled «قالب رسمی تأییدنشده». Real
submission needs a certificate, the official format and a verified sample.
Selling is never blocked: queueing happens lazily when the queue page is
opened (or the sync button is pressed), never inside invoice posting.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.commerce.models import Invoice
from apps.core.context_processors import get_request_business
from apps.core.listing import fa_money, fa_number, section
from apps.core.permissions import PERM_MANAGE_SETTINGS, PERM_VIEW_REPORTS
from apps.core.services import extract_client_ip, require_business_permission
from apps.core.types import gregorian_to_jalali
from apps.reporting.models import ModianQueueEntry

EXPORT_FORMAT_LABEL = "قالب رسمی تأییدنشده"
_QUEUED_TYPES = (Invoice.TYPE_SALES, Invoice.TYPE_SALES_RETURN)


def buyer_warnings(invoice: Invoice) -> list[str]:
    """Explicit warnings for incomplete buyer data — never silent.

    Party records carry name/phone only in this phase; a missing phone or
    the walk-in customer means the buyer is not identified well enough for
    a later real submission, and unknown tax labels are flagged too.
    """
    warnings: list[str] = []
    party_snap = invoice.party_snapshot or {}
    if invoice.party.is_system:
        warnings.append("خریدار مشخص نیست (مشتری متفرقه)؛ برای ارسال واقعی باید خریدار معلوم باشد.")
    if not (party_snap.get("phone") or invoice.party.phone):
        warnings.append("تلفن خریدار ثبت نشده است.")
    if any(ln.tax_label_snapshot == "unknown" for ln in invoice.lines.all()):
        warnings.append("برچسب معاف/مشمول بعضی ردیف‌ها نامشخص است.")
    return warnings


def invoice_payload(invoice: Invoice) -> dict[str, Any]:
    """Our own invoice data for later submission or handover to an accountant.

    Field names are ours, not the official schema — that schema is not
    guessed in this phase.
    """
    lines = []
    for ln in invoice.lines.all().order_by("line_no", "id"):
        snap = ln.item_snapshot or {}
        lines.append({
            "line_no": ln.line_no,
            "item_code": snap.get("code", ""),
            "item_name": snap.get("name", ""),
            "qty_milli": int(ln.qty_milli),
            "unit_price_rial": int(ln.unit_price_rial),
            "net_amount_rial": int(ln.net_amount_rial),
            "tax_label": ln.tax_label_snapshot,
            "tax_rate_percent": int(ln.tax_rate_percent_snapshot),
            "tax_amount_rial": int(ln.tax_amount_rial),
        })
    party_snap = invoice.party_snapshot or {}
    jalali = gregorian_to_jalali(invoice.effective_date)
    reference = invoice.reference_invoice
    return {
        "snapshot_version": 1,
        "invoice_type": invoice.invoice_type,
        "invoice_number": invoice.number,
        "reference_invoice_number": reference.number if reference else None,
        "effective_date": invoice.effective_date.isoformat(),
        "effective_date_jalali": str(jalali),
        # Period frozen from the invoice date itself; a late submission
        # must never move the invoice into the submission period.
        "tax_period": {
            "jalali_year": jalali.year,
            "jalali_month": jalali.month,
            "jalali_quarter": (jalali.month - 1) // 3 + 1,
        },
        "buyer": {
            "name": party_snap.get("name") or invoice.party.name,
            "phone": party_snap.get("phone") or invoice.party.phone,
            "is_walk_in": bool(invoice.party.is_system),
        },
        "buyer_warnings": buyer_warnings(invoice),
        "gross_total_rial": int(invoice.gross_total_rial),
        "invoice_discount_rial": int(invoice.invoice_discount_rial),
        "tax_total_rial": int(invoice.tax_total_rial),
        "net_total_rial": int(invoice.net_total_rial),
        "lines": lines,
    }


def _initial_status(business: Any) -> str:
    if getattr(business, "modian_certificate_declared", False):
        return ModianQueueEntry.STATUS_READY
    return ModianQueueEntry.STATUS_AWAITING_CERTIFICATE


def sync_queue(business: Any) -> int:
    """Queue every posted sales invoice that has no entry yet. Returns count.

    No-op (0) while the switch is off. Idempotent: one entry per invoice.
    Entries waiting for a certificate move to «آماده» once the user declares
    having one; sent/rejected history is never rewritten.
    """
    if not getattr(business, "modian_enabled", False):
        return 0
    created = 0
    invoices = (
        Invoice.objects.filter(
            business=business,
            status=Invoice.STATUS_POSTED,
            invoice_type__in=_QUEUED_TYPES,
            modian_queue_entry__isnull=True,
        )
        .select_related("party")
        .prefetch_related("lines")
        .order_by("id")
    )
    for invoice in invoices:
        payload = invoice_payload(invoice)
        ModianQueueEntry.objects.create(
            business=business,
            invoice=invoice,
            internal_id=uuid.uuid4(),
            status=_initial_status(business),
            payload_snapshot=payload,
            tax_period_year=payload["tax_period"]["jalali_year"],
            tax_period_month=payload["tax_period"]["jalali_month"],
            buyer_warnings=payload["buyer_warnings"],
        )
        created += 1
    _reconcile_reversed(business)
    if getattr(business, "modian_certificate_declared", False):
        ModianQueueEntry.objects.filter(
            business=business,
            status=ModianQueueEntry.STATUS_AWAITING_CERTIFICATE,
        ).update(status=ModianQueueEntry.STATUS_READY)
    return created


def _reconcile_reversed(business: Any) -> None:
    """Invoices reversed after queueing must not be submitted.

    Not-yet-sent entries become «ابطال‌شده». An already (test-)sent entry
    keeps its history but is flagged: a real submission would need the
    corrective/return invoice, which queues as its own entry.
    """
    reversed_entries = ModianQueueEntry.objects.filter(
        business=business, invoice__status=Invoice.STATUS_REVERSED
    ).exclude(status=ModianQueueEntry.STATUS_CANCELLED)
    for entry in reversed_entries:
        if entry.status == ModianQueueEntry.STATUS_SENT:
            note = "فاکتور بعد از ارسال آزمایشی معکوس شد؛ اصلاحیه/برگشت آن جداگانه در صف می‌آید."
            if entry.last_message != note:
                entry.last_message = note
                entry.save(update_fields=["last_message", "updated_at"])
        else:
            entry.status = ModianQueueEntry.STATUS_CANCELLED
            entry.last_message = "فاکتور معکوس شد و این ردیف ارسال نمی‌شود."
            entry.save(update_fields=["status", "last_message", "updated_at"])


class FakeModianGateway:
    """Test gateway: no network, no claim of a real submission.

    ``outcome`` is "accept" or "reject" so the status cycle can be exercised
    end to end before any real gateway exists.
    """

    def __init__(self, outcome: str = "accept") -> None:
        if outcome not in ("accept", "reject"):
            raise ValueError("نتیجهٔ درگاه آزمایشی معتبر نیست.")
        self.outcome = outcome

    def send(self, entry: ModianQueueEntry) -> dict[str, str]:
        if self.outcome == "accept":
            return {
                "status": ModianQueueEntry.STATUS_SENT,
                "ref": f"TEST-{entry.internal_id.hex[:12]}",
                "message": "ارسال آزمایشی با درگاه ساختگی انجام شد؛ ارسال واقعی نیست.",
            }
        return {
            "status": ModianQueueEntry.STATUS_REJECTED,
            "ref": "",
            "message": "رد آزمایشی با درگاه ساختگی؛ پاسخ سامانهٔ واقعی نیست.",
        }


def attempt_send(
    entry: ModianQueueEntry, *, gateway: FakeModianGateway | None = None
) -> ModianQueueEntry:
    """Run one entry through the fake gateway; never touches the network.

    Without a declared certificate the entry stays «در انتظار گواهی» and no
    attempt is counted. A sent entry is final in this phase.
    """
    with transaction.atomic():
        # Row lock: two simultaneous attempts cannot both send.
        entry = (
            ModianQueueEntry.objects.select_for_update()
            .select_related("business")
            .get(pk=entry.pk)
        )
        return _attempt_send_locked(entry, gateway=gateway)


def _attempt_send_locked(
    entry: ModianQueueEntry, *, gateway: FakeModianGateway | None = None
) -> ModianQueueEntry:
    business = entry.business
    if entry.status == ModianQueueEntry.STATUS_CANCELLED:
        entry.last_message = "فاکتور ابطال‌شده ارسال نمی‌شود."
        entry.save(update_fields=["last_message", "updated_at"])
        return entry
    if not getattr(business, "modian_enabled", False):
        entry.last_message = "آماده‌سازی سامانهٔ مؤدیان در تنظیمات خاموش است."
        entry.save(update_fields=["last_message", "updated_at"])
        return entry
    if entry.status == ModianQueueEntry.STATUS_SENT:
        entry.last_message = "این فاکتور قبلاً ارسال آزمایشی شده و دوباره ارسال نمی‌شود."
        entry.save(update_fields=["last_message", "updated_at"])
        return entry
    if not getattr(business, "modian_certificate_declared", False):
        entry.status = ModianQueueEntry.STATUS_AWAITING_CERTIFICATE
        entry.last_message = "گواهی اعلام نشده است؛ فاکتور در صف می‌ماند و فروش ادامه دارد."
        entry.save(update_fields=["status", "last_message", "updated_at"])
        return entry
    result = (gateway or FakeModianGateway()).send(entry)
    entry.status = result["status"]
    entry.gateway_ref = result["ref"]
    entry.last_message = result["message"]
    entry.attempts += 1
    entry.sent_at = timezone.now() if result["status"] == ModianQueueEntry.STATUS_SENT else None
    entry.save(update_fields=[
        "status", "gateway_ref", "last_message", "attempts", "sent_at", "updated_at",
    ])
    return entry


def retry_entry(entry: ModianQueueEntry) -> ModianQueueEntry:
    """Put a rejected entry back in line (ready, or waiting for a certificate)."""
    if entry.status != ModianQueueEntry.STATUS_REJECTED:
        return entry
    entry.status = _initial_status(entry.business)
    entry.last_message = "برای تلاش دوباره در صف قرار گرفت."
    entry.save(update_fields=["status", "last_message", "updated_at"])
    return entry


def export_payload(business: Any) -> dict[str, Any]:
    """Queue data for later submission or handover to an accountant."""
    entries = (
        ModianQueueEntry.objects.filter(business=business)
        .select_related("invoice", "invoice__party")
        .prefetch_related("invoice__lines")
        .order_by("id")
    )
    return {
        "format_label": EXPORT_FORMAT_LABEL,
        "note": (
            "این فایل دادهٔ فاکتورهای صف سامانهٔ مؤدیان است و قالب رسمی "
            "ارسال نیست؛ برای ارسال بعدی یا تحویل به حسابدار نگه داشته می‌شود."
        ),
        "business_name": business.name,
        "generated_at": timezone.now().isoformat(),
        "entries": [
            {
                # Our queue id only — explicitly not an official tax id.
                "internal_queue_id": str(entry.internal_id),
                "internal_queue_id_note": "شناسهٔ داخلی صف است و شناسهٔ یکتای مالیاتی رسمی نیست.",
                "status": entry.status,
                "status_label": entry.get_status_display(),
                "tax_period": {
                    "jalali_year": entry.tax_period_year,
                    "jalali_month": entry.tax_period_month,
                },
                "buyer_warnings": entry.buyer_warnings,
                # Frozen snapshot: later item/rate/toggle/party edits must
                # never change what was queued.
                "invoice": entry.payload_snapshot or invoice_payload(entry.invoice),
            }
            for entry in entries
        ],
    }


@login_required
@require_http_methods(["GET", "POST"])
def modian_queue_view(request: HttpRequest) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(
        request.user, business, PERM_VIEW_REPORTS,
        resource_type="ModianQueueEntry", ip_address=extract_client_ip(request),
        action_label="modian_queue",
    )
    if request.method == "POST":
        require_business_permission(
            request.user, business, PERM_MANAGE_SETTINGS,
            resource_type="ModianQueueEntry", ip_address=extract_client_ip(request),
            action_label="modian_queue_action",
        )
        action = request.POST.get("action", "")
        if action == "export":
            payload = json.dumps(export_payload(business), ensure_ascii=False, indent=2)
            resp = HttpResponse(payload, content_type="application/json; charset=utf-8")
            resp["Content-Disposition"] = 'attachment; filename="modian-queue-export.json"'
            return resp
        if not business.modian_enabled:
            messages.error(
                request,
                "آماده‌سازی سامانهٔ مؤدیان در تنظیمات خاموش است؛ اول آن را روشن کنید.",
            )
            return redirect("reporting:modian_queue")
        if action == "sync":
            created = sync_queue(business)
            messages.success(
                request,
                f"صف به‌روز شد؛ {fa_number(created)} فاکتور تازه در صف قرار گرفت."
                if created else "فاکتور تازه‌ای برای صف نبود.",
            )
        elif action in ("send_test", "reject_test", "retry"):
            entry = get_object_or_404(
                ModianQueueEntry, pk=request.POST.get("entry_id"), business=business
            )
            if action == "retry":
                retry_entry(entry)
                messages.success(request, "فاکتور برای تلاش دوباره در صف قرار گرفت.")
            else:
                outcome = "accept" if action == "send_test" else "reject"
                attempt_send(entry, gateway=FakeModianGateway(outcome))
                messages.success(request, entry.last_message)
        return redirect("reporting:modian_queue")

    # Lazy sync on open: posting a sale never waits for the queue.
    sync_queue(business)
    entries = list(
        ModianQueueEntry.objects.filter(business=business)
        .select_related("invoice", "invoice__party")
        .order_by("-queued_at", "-id")[:200]
    )
    unit = business.display_currency
    counts = {code: 0 for code, _label in ModianQueueEntry.STATUS_CHOICES}
    for entry in ModianQueueEntry.objects.filter(business=business).values_list(
        "status", flat=True
    ):
        counts[entry] = counts.get(entry, 0) + 1
    rows = [
        {
            "entry": entry,
            "invoice_number_fa": fa_number(entry.invoice.number),
            "date_fa": fa_number(str(gregorian_to_jalali(entry.invoice.effective_date))),
            "net_fa": fa_money(entry.invoice.net_total_rial, unit),
            "tax_fa": fa_money(entry.invoice.tax_total_rial, unit),
            "attempts_fa": fa_number(entry.attempts),
            "period_fa": fa_number(f"{entry.tax_period_year}/{entry.tax_period_month:02d}"),
            "internal_short": str(entry.internal_id)[:8],
        }
        for entry in entries
    ]
    return render(
        request,
        "reporting/modian_queue.html",
        {
            "business": business,
            "section": section("reports"),
            "rows": rows,
            "counts": [
                (label, fa_number(counts.get(code, 0)))
                for code, label in ModianQueueEntry.STATUS_CHOICES
            ],
            "export_label": EXPORT_FORMAT_LABEL,
        },
    )

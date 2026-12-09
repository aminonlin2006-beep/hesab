"""Batch 5: reminders on documents («مشتری گفته ۱۵ روز دیگر تسویه می‌کند»).

A reminder shows on the dashboard from `days_before` days before the due date until the document is
settled, deleted or the reminder is switched off. Today: invoices. Cheques and CRM follow-ups can
use the same table (doc_type / doc_id).
"""
from __future__ import annotations

import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.core.context_processors import get_request_business
from apps.core.models import Reminder
from apps.core.permissions import PERM_POST_DOCUMENT
from apps.core.services import extract_client_ip, require_business_permission


def set_reminder(*, business, doc_type: str, doc_id: int, due_date: datetime.date | None,
                 days_before: int = 2, note: str = "", is_active: bool = True, actor=None) -> Reminder | None:
    """Create, change or switch off the reminder of a document. No date and none yet → nothing."""
    existing = Reminder.objects.filter(business=business, doc_type=doc_type, doc_id=doc_id).first()
    if due_date is None:
        if existing and existing.is_active:
            existing.is_active = False
            existing.save(update_fields=["is_active"])
        return existing
    days_before = max(0, min(int(days_before or 0), 60))
    if existing is None:
        return Reminder.objects.create(
            business=business, doc_type=doc_type, doc_id=doc_id, due_date=due_date,
            days_before=days_before, note=(note or "")[:200], is_active=is_active, created_by=actor,
        )
    existing.due_date, existing.days_before, existing.is_active = due_date, days_before, is_active
    existing.note = (note or existing.note)[:200]
    existing.save(update_fields=["due_date", "days_before", "is_active", "note"])
    return existing


def reminder_for(business, doc_type: str, doc_id) -> Reminder | None:
    if business is None or not doc_id:
        return None
    return Reminder.objects.filter(business=business, doc_type=doc_type, doc_id=doc_id).first()


def due_reminders(business, today: datetime.date, limit: int = 20) -> list[dict]:
    """Active reminders whose time has come and whose document is still open."""
    from apps.commerce.models import Invoice
    from apps.core.doclinks import doc_title, doc_url
    from apps.core.listing import fa_date, fa_money
    from apps.core.types import to_persian_digits as to_fa
    from apps.treasury.allocations import get_invoice_open_balance

    rows: list[dict] = []
    for r in Reminder.objects.filter(business=business, is_active=True, due_date__lte=today + datetime.timedelta(days=60)):
        if r.due_date - datetime.timedelta(days=r.days_before) > today:
            continue
        if r.doc_type == "invoice":
            inv = Invoice.objects.filter(pk=r.doc_id, business=business).select_related("party").first()
            if inv is None or inv.status != Invoice.STATUS_POSTED:
                continue
            open_amount = get_invoice_open_balance(inv)["open_balance"]
            if open_amount <= 0:
                continue
            rows.append({
                "id": r.id,
                "title": doc_title(f"invoice_{inv.invoice_type}", inv.id),
                "url": doc_url("invoice", inv.id),
                "amount": fa_money(open_amount, business.display_currency),
                "due": fa_date(r.due_date),
                "days_left": (r.due_date - today).days,
                "note": r.note,
            })
        elif r.doc_type == "cheque":
            from apps.treasury.models import Cheque

            ch = Cheque.objects.filter(pk=r.doc_id, business=business).select_related("party").first()
            if ch is None or ch.status not in (Cheque.ST_IN_HAND, Cheque.ST_ISSUED):
                continue
            rows.append({
                "id": r.id,
                "title": f"سررسید {ch.get_kind_display()} {to_fa(ch.serial)} — {ch.party.name}",
                "url": doc_url("cheque", ch.id),
                "amount": fa_money(ch.amount_rial, business.display_currency),
                "due": fa_date(r.due_date),
                "days_left": (r.due_date - today).days,
                "note": r.note,
            })
        if len(rows) >= limit:
            break
    rows.sort(key=lambda x: x["days_left"])
    return rows


@login_required
@require_POST
def reminder_set_view(request: HttpRequest) -> HttpResponse:
    from apps.core.attachments import _doc_exists
    from apps.core.form_inputs import parse_form_date

    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")
    require_business_permission(request.user, business, PERM_POST_DOCUMENT, resource_type="Reminder",
                                ip_address=extract_client_ip(request))
    nxt = request.POST.get("next") or "/"
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        nxt = "/"
    doc_type = (request.POST.get("doc_type") or "").strip()
    raw_id = (request.POST.get("doc_id") or "").strip()
    try:
        if not raw_id.isdigit() or not _doc_exists(business, doc_type, int(raw_id)):
            raise ValidationError("سند پیدا نشد.")
        raw_date = (request.POST.get("due_date_jalali") or "").strip()
        due = parse_form_date(raw_date, label="تاریخ موعد") if raw_date else None
        days = int(request.POST.get("days_before") or 2) if str(request.POST.get("days_before") or "2").isdigit() else 2
        set_reminder(business=business, doc_type=doc_type, doc_id=int(raw_id), due_date=due, days_before=days,
                     note=request.POST.get("note", ""), is_active=request.POST.get("is_active") == "on",
                     actor=request.user)
        messages.success(request, "یادآوری ذخیره شد." if due else "یادآوری خاموش شد.")
    except (ValueError, ValidationError) as exc:
        messages.error(request, exc.messages[0] if hasattr(exc, "messages") else str(exc))
    return redirect(nxt)

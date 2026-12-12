"""Assistant UI (phase 19): draft only, posting stays with the user."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.assistant.models import AiDraft
from apps.assistant.services import (
    AiProviderError,
    AiUnavailable,
    confirm_draft,
    create_draft,
    discard_draft,
    provider_configured,
)
from apps.commerce.models import Party
from apps.core.context_processors import get_request_business
from apps.core.modules import module_disabled_response
from apps.inventory.models import Item


def _business(request: HttpRequest):
    business, _ = get_request_business(request)
    return business


@login_required
@require_http_methods(["GET", "POST"])
def draft_create_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = module_disabled_response(request, business, "ai_assistant")
    if closed is not None:
        return closed
    if request.method == "POST":
        try:
            draft = create_draft(
                business=business,
                actor=request.user,
                text=request.POST.get("text", ""),
                consent=request.POST.get("consent") == "on",
            )
        except (ValidationError, AiUnavailable, AiProviderError) as exc:
            messages.error(request, str(exc))
            return redirect("assistant:draft_create")
        return redirect("assistant:draft_detail", draft_id=draft.pk)
    return render(
        request,
        "assistant/draft_create.html",
        {"configured": provider_configured()},
    )


@login_required
@require_http_methods(["GET"])
def draft_list_view(request: HttpRequest) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = module_disabled_response(request, business, "ai_assistant")
    if closed is not None:
        return closed
    drafts = AiDraft.objects.filter(business=business)
    return render(request, "assistant/draft_list.html", {"drafts": drafts})


@login_required
@require_http_methods(["GET", "POST"])
def draft_detail_view(request: HttpRequest, draft_id: int) -> HttpResponse:
    business = _business(request)
    if business is None:
        return redirect("core:business_select")
    closed = module_disabled_response(request, business, "ai_assistant")
    if closed is not None:
        return closed
    draft = get_object_or_404(AiDraft, business=business, pk=draft_id)
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            if action == "discard":
                discard_draft(draft=draft, actor=request.user)
                messages.success(request, "پیش‌نویس کنار گذاشته شد.")
                return redirect("assistant:draft_list")
            lines = []
            for index in range(len(draft.parsed.get("lines", []))):
                qty = request.POST.get(f"qty_{index}", "0")
                price = request.POST.get(f"price_{index}", "0")
                lines.append(
                    {
                        "item_id": request.POST.get(f"item_{index}", ""),
                        "qty_milli": int(float(qty or 0) * 1000),
                        "unit_price_rial": int(price or 0),
                    }
                )
            invoice = confirm_draft(
                draft=draft,
                actor=request.user,
                party_id=int(request.POST.get("party_id") or 0),
                lines=lines,
            )
        except (ValidationError, ValueError) as exc:
            messages.error(request, str(exc))
            return redirect("assistant:draft_detail", draft_id=draft.pk)
        messages.success(
            request,
            "فاکتور پیش‌نویس ساخته شد؛ ثبت قطعی آن با خودتان است.",
        )
        return redirect("commerce:invoice_detail", invoice_id=invoice.pk)
    parties = Party.objects.filter(business=business, is_active=True).order_by("name")
    items = Item.objects.filter(business=business, is_active=True).order_by("name")
    rows = [
        {**line, "qty": (line.get("qty_milli") or 0) / 1000}
        for line in draft.parsed.get("lines", [])
    ]
    return render(
        request,
        "assistant/draft_detail.html",
        {"draft": draft, "rows": rows, "parties": parties, "items": items},
    )

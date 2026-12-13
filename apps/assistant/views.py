"""Assistant UI (phases 19-20): draft only, posting stays with the user."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.core.form_inputs import parse_form_amount
from apps.core.types import loose_milli
from apps.assistant.models import AiDraft
from apps.assistant.services import (
    AiProviderError,
    AiUnavailable,
    confirm_draft,
    create_draft,
    create_draft_from_image,
    discard_draft,
    provider_configured,
)
from apps.commerce.models import Party
from apps.core.context_processors import get_request_business
from apps.core.modules import module_disabled_response
from apps.core.permissions import PERM_POST_DOCUMENT
from apps.core.services import extract_client_ip, require_business_permission
from apps.inventory.models import Item
from apps.ledger.models import Account
from apps.treasury.models import FinancialAccount


def _business(request: HttpRequest):
    business, _ = get_request_business(request)
    if business is not None:
        # Review 2026-12-13: drafts hold source text, names and amounts; only
        # members who may record documents see them (same as the services).
        require_business_permission(
            request.user, business, PERM_POST_DOCUMENT, resource_type="AiDraft",
            ip_address=extract_client_ip(request), action_label="assistant_access",
        )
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
        kind = request.POST.get("kind", AiDraft.KIND_SALES)
        consent = request.POST.get("consent") == "on"
        try:
            if request.FILES.get("image"):
                draft = create_draft_from_image(
                    business=business,
                    actor=request.user,
                    upload=request.FILES["image"],
                    consent=consent,
                    kind=kind,
                    keep_image=request.POST.get("keep_image") == "on",
                )
            else:
                draft = create_draft(
                    business=business,
                    actor=request.user,
                    text=request.POST.get("text", ""),
                    consent=consent,
                    kind=kind,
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
            if draft.kind == AiDraft.KIND_EXPENSE:
                tx = confirm_draft(
                    draft=draft,
                    actor=request.user,
                    party_id=int(request.POST.get("party_id") or 0),
                    amount_rial=parse_form_amount(request.POST.get("amount_rial"), business.display_currency, label="مبلغ"),
                    account_id=int(request.POST.get("account_id") or 0),
                    financial_account_id=int(
                        request.POST.get("financial_account_id") or 0
                    ),
                    description=request.POST.get("description", ""),
                )
                messages.success(
                    request,
                    "سند هزینهٔ پیش‌نویس ساخته شد؛ ثبت قطعی آن با خودتان است.",
                )
                return redirect("treasury:tx_detail", tx_id=tx.pk)
            lines = []
            for index in range(len(draft.parsed.get("lines", []))):
                qty = request.POST.get(f"qty_{index}", "0")
                price = request.POST.get(f"price_{index}", "0")
                lines.append(
                    {
                        "item_id": request.POST.get(f"item_{index}", ""),
                        "qty_milli": loose_milli(qty),
                        "unit_price_rial": parse_form_amount(price, business.display_currency, label="قیمت واحد"),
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
    accounts = Account.objects.filter(
        business=business, is_postable=True, is_active=True,
        code__startswith="61",
    ).order_by("code")
    financial_accounts = FinancialAccount.objects.filter(
        business=business, is_active=True
    ).order_by("name")
    rows = [
        {**line, "qty": (line.get("qty_milli") or 0) / 1000}
        for line in draft.parsed.get("lines", [])
    ]
    return render(
        request,
        "assistant/draft_detail.html",
        {
            "draft": draft, "rows": rows, "parties": parties, "items": items,
            "accounts": accounts, "financial_accounts": financial_accounts,
        },
    )

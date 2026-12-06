"""Batch 5-C2: Revocable read-only public links for invoices and party statements.

Imported at the end of apps.commerce.models so Django registers PublicLink under commerce.
Public views require no login, render only the linked document via base.html's guest_content
block, and expose zero internal menus or links.
"""

from __future__ import annotations

import secrets

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import models
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from apps.core.context_processors import get_request_business
from apps.core.logo import serve_business_logo
from apps.core.models import AuditEvent
from apps.core.permissions import PERM_POST_DOCUMENT
from apps.core.services import (
    extract_client_ip,
    record_audit_event,
    require_business_permission,
)
from apps.core.types import amount_in_words, jalali_to_gregorian


def generate_public_token() -> str:
    """Return a URL-safe random token with ~256 bits of entropy."""
    return secrets.token_urlsafe(32)


class PublicLink(models.Model):
    """Revocable read-only public link to a single invoice or party statement."""

    KIND_INVOICE = "invoice"
    KIND_PARTY_STATEMENT = "party_statement"
    KIND_CHOICES = [
        (KIND_INVOICE, "فاکتور"),
        (KIND_PARTY_STATEMENT, "صورت‌حساب شخص"),
    ]

    business = models.ForeignKey(
        "core.Business",
        on_delete=models.PROTECT,
        related_name="public_links",
    )
    kind = models.CharField("نوع سند", max_length=24, choices=KIND_CHOICES, db_index=True)
    invoice = models.ForeignKey(
        "commerce.Invoice",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="public_links",
    )
    party = models.ForeignKey(
        "commerce.Party",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="public_links",
    )
    fiscal_year = models.ForeignKey(
        "ledger.FiscalYear",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    date_from = models.DateField("از تاریخ", null=True, blank=True)
    date_to = models.DateField("تا تاریخ", null=True, blank=True)
    detail = models.BooleanField("با ریز اقلام", default=False)
    token = models.CharField("توکن", max_length=64, unique=True, db_index=True)
    is_active = models.BooleanField("فعال", default=True, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField("زمان ابطال", null=True, blank=True)

    class Meta:
        verbose_name = "لینک عمومی"
        verbose_name_plural = "لینک‌های عمومی"
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} ({'فعال' if self.is_active else 'باطل‌شده'})"

    def get_public_path(self) -> str:
        return reverse("commerce:public_document", args=[self.token])


def create_invoice_public_link(*, business, invoice, actor, ip_address: str | None = None) -> PublicLink:
    """Create a new active read-only public link for an invoice."""
    if invoice.business_id != business.id:
        raise ValidationError("فاکتور متعلق به این کسب‌وکار نیست.")
    link = PublicLink.objects.create(
        business=business,
        kind=PublicLink.KIND_INVOICE,
        invoice=invoice,
        token=generate_public_token(),
        created_by=actor,
    )
    record_audit_event(
        event_type="public_link_created",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=actor,
        resource_type="PublicLink",
        resource_id=str(link.pk),
        details={"kind": link.kind, "invoice_id": invoice.pk},
        ip_address=ip_address,
    )
    return link


def create_statement_public_link(
    *,
    business,
    party,
    fiscal_year=None,
    date_from=None,
    date_to=None,
    detail: bool = False,
    actor,
    ip_address: str | None = None,
) -> PublicLink:
    """Create a new active read-only public link for a party statement."""
    if party.business_id != business.id:
        raise ValidationError("شخص متعلق به این کسب‌وکار نیست.")
    if fiscal_year is not None and fiscal_year.business_id != business.id:
        raise ValidationError("سال مالی متعلق به این کسب‌وکار نیست.")
    link = PublicLink.objects.create(
        business=business,
        kind=PublicLink.KIND_PARTY_STATEMENT,
        party=party,
        fiscal_year=fiscal_year,
        date_from=date_from,
        date_to=date_to,
        detail=bool(detail),
        token=generate_public_token(),
        created_by=actor,
    )
    record_audit_event(
        event_type="public_link_created",
        status=AuditEvent.STATUS_SUCCESS,
        business=business,
        actor=actor,
        resource_type="PublicLink",
        resource_id=str(link.pk),
        details={"kind": link.kind, "party_id": party.pk},
        ip_address=ip_address,
    )
    return link


def revoke_public_link(*, link: PublicLink, actor, ip_address: str | None = None) -> PublicLink:
    """Revoke an active public link so it immediately returns 404."""
    if link.is_active:
        link.is_active = False
        link.revoked_at = timezone.now()
        link.save(update_fields=["is_active", "revoked_at"])
        record_audit_event(
            event_type="public_link_revoked",
            status=AuditEvent.STATUS_SUCCESS,
            business=link.business,
            actor=actor,
            resource_type="PublicLink",
            resource_id=str(link.pk),
            details={"kind": link.kind},
            ip_address=ip_address,
        )
    return link


def active_links_for_invoice(business, invoice_id: int) -> list[PublicLink]:
    return list(
        PublicLink.objects.filter(
            business=business,
            kind=PublicLink.KIND_INVOICE,
            invoice_id=invoice_id,
            is_active=True,
        ).order_by("-created_at", "-id")
    )


def active_links_for_party(business, party_id: int) -> list[PublicLink]:
    return list(
        PublicLink.objects.filter(
            business=business,
            kind=PublicLink.KIND_PARTY_STATEMENT,
            party_id=party_id,
            is_active=True,
        ).order_by("-created_at", "-id")
    )


def _safe_next(request: HttpRequest) -> str:
    nxt = (request.POST.get("next") or "").strip() or "/"
    return nxt if url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}) else "/"


@login_required
@require_POST
def public_link_create_view(request: HttpRequest) -> HttpResponse:
    from apps.commerce.models import Invoice, Party
    from apps.ledger.models import FiscalYear

    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_POST_DOCUMENT,
        resource_type="PublicLink",
        ip_address=ip,
        action_label="create_public_link",
    )

    kind = (request.POST.get("kind") or "").strip()
    try:
        if kind == PublicLink.KIND_INVOICE:
            raw_id = (request.POST.get("invoice_id") or "").strip()
            if not raw_id.isdigit():
                raise ValidationError("فاکتور مشخص نشده است.")
            inv = get_object_or_404(Invoice, pk=int(raw_id), business=business)
            create_invoice_public_link(business=business, invoice=inv, actor=request.user, ip_address=ip)
            messages.success(request, "لینک عمومی فاکتور ساخته شد.")
        elif kind == PublicLink.KIND_PARTY_STATEMENT:
            raw_id = (request.POST.get("party_id") or "").strip()
            if not raw_id.isdigit():
                raise ValidationError("شخص مشخص نشده است.")
            party = get_object_or_404(Party, pk=int(raw_id), business=business)
            fy = None
            raw_fy = (request.POST.get("fiscal_year_id") or "").strip()
            if raw_fy.isdigit():
                fy = FiscalYear.objects.filter(pk=int(raw_fy), business=business).first()
            date_from = None
            date_to = None
            raw_from = (request.POST.get("date_from") or "").strip()
            raw_to = (request.POST.get("date_to") or "").strip()
            try:
                if raw_from:
                    date_from = jalali_to_gregorian(raw_from)
                if raw_to:
                    date_to = jalali_to_gregorian(raw_to)
            except ValueError as exc:
                raise ValidationError("تاریخ واردشده معتبر نیست.") from exc
            detail = request.POST.get("detail") == "1"
            create_statement_public_link(
                business=business,
                party=party,
                fiscal_year=fy,
                date_from=date_from,
                date_to=date_to,
                detail=detail,
                actor=request.user,
                ip_address=ip,
            )
            messages.success(request, "لینک عمومی صورت‌حساب ساخته شد.")
        else:
            raise ValidationError("نوع سند نامعتبر است.")
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect(_safe_next(request))


@login_required
@require_POST
def public_link_revoke_view(request: HttpRequest, link_id: int) -> HttpResponse:
    business, _ = get_request_business(request)
    if business is None:
        return redirect("core:business_select")

    ip = extract_client_ip(request)
    require_business_permission(
        request.user,
        business,
        PERM_POST_DOCUMENT,
        resource_type="PublicLink",
        resource_id=str(link_id),
        ip_address=ip,
        action_label="revoke_public_link",
    )
    link = get_object_or_404(PublicLink, pk=link_id, business=business)
    revoke_public_link(link=link, actor=request.user, ip_address=ip)
    messages.success(request, "لینک عمومی باطل شد.")
    return redirect(_safe_next(request))


@require_GET
def public_document_view(request: HttpRequest, token: str) -> HttpResponse:
    """Unauthenticated read-only view for a single invoice or party statement."""
    link = (
        PublicLink.objects.select_related(
            "business",
            "invoice__party",
            "invoice__fiscal_year",
            "invoice__reference_invoice",
            "party",
            "fiscal_year",
        )
        .filter(token=token, is_active=True)
        .first()
    )
    if link is None:
        raise Http404("این لینک معتبر نیست یا باطل شده است.")

    business = link.business
    logo_url = reverse("commerce:public_logo", args=[link.token]) if business.logo else ""

    if link.kind == PublicLink.KIND_INVOICE and link.invoice is not None:
        from apps.commerce.editing import shipping_rows
        from apps.commerce.previews import invoice_party_balances

        inv = link.invoice
        lines = list(inv.lines.select_related("item", "expense_account").order_by("line_no"))
        return render(
            request,
            "commerce/public_invoice.html",
            {
                "public_view": True,
                "business": business,
                "logo_url": logo_url,
                "invoice": inv,
                "lines": lines,
                "net_total_words": amount_in_words(inv.net_total_rial, business.display_currency),
                "shipping_rows": shipping_rows(inv.shipping),
                "party_balances": invoice_party_balances(inv),
            },
        )

    if link.kind == PublicLink.KIND_PARTY_STATEMENT and link.party is not None:
        from apps.ledger.models import FiscalYear
        from apps.reporting.services import party_statement_report
        from apps.reporting.statement import enrich_statement

        fy = link.fiscal_year or (
            FiscalYear.objects.filter(business=business, status=FiscalYear.STATUS_OPEN)
            .order_by("-start_date")
            .first()
            or FiscalYear.objects.filter(business=business).order_by("-start_date").first()
        )
        statement = None
        error = ""
        if fy is not None:
            try:
                statement = enrich_statement(
                    party_statement_report(
                        fiscal_year=fy,
                        party=link.party,
                        date_from=link.date_from,
                        date_to=link.date_to,
                    ),
                    business=business,
                    detail=link.detail,
                )
            except ValidationError as exc:
                error = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
        else:
            error = "سال مالی فعالی پیدا نشد."

        return render(
            request,
            "commerce/public_statement.html",
            {
                "public_view": True,
                "business": business,
                "logo_url": logo_url,
                "party": link.party,
                "fy": fy,
                "statement": statement,
                "error": error,
            },
        )

    raise Http404("سند مرتبط پیدا نشد.")


@require_GET
def public_logo_view(request: HttpRequest, token: str) -> HttpResponse:
    """Serve the business logo for a valid active public link (no login required)."""
    link = (
        PublicLink.objects.select_related("business")
        .filter(token=token, is_active=True)
        .first()
    )
    if link is None:
        raise Http404("لینک معتبر نیست.")
    return serve_business_logo(link.business)

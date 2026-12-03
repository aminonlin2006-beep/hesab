from django.apps import AppConfig


def _reporting_dashboard_provider(business, user, perms: set[str]) -> dict:
    from django.urls import reverse

    from apps.commerce.models import Invoice
    from apps.core.types import today_tehran
    from apps.ledger.models import FiscalYear
    from apps.reporting.services import dashboard_kpis
    from apps.treasury.models import CashTransaction

    if "view_reports" not in perms:
        return {}

    fiscal_years = list(FiscalYear.objects.filter(business=business).order_by("-start_date"))
    fy = next((f for f in fiscal_years if f.status == FiscalYear.STATUS_OPEN), None) or (
        fiscal_years[0] if fiscal_years else None
    )
    if fy is None:
        return {"fy": None, "kpis": None, "recent_docs": [], "today_sales_count": 0, "cash_bank_total": 0}

    can_view_profit = "view_profit_cost" in perms
    kpis = dashboard_kpis(fiscal_year=fy, include_profit=can_view_profit)
    today = today_tehran()
    today_sales_count = Invoice.objects.filter(
        business=business,
        fiscal_year=fy,
        status=Invoice.STATUS_POSTED,
        invoice_type=Invoice.TYPE_SALES,
        effective_date=today,
    ).count()

    recent_docs: list[dict] = []
    for inv in (
        Invoice.objects.filter(business=business)
        .select_related("party")
        .order_by("-effective_date", "-id")[:6]
    ):
        recent_docs.append(
            {
                "number": str(inv.number) if inv.number else "—",
                "type_label": inv.get_invoice_type_display(),
                "party_name": inv.party.name if inv.party_id else "—",
                "effective_date": inv.effective_date,
                "amount_rial": inv.net_total_rial,
                "status": inv.status,
                "status_label": inv.get_status_display(),
                "url": reverse("commerce:invoice_detail", args=[inv.id]),
            }
        )
    for tx in (
        CashTransaction.objects.filter(business=business)
        .select_related("party")
        .order_by("-effective_date", "-id")[:6]
    ):
        recent_docs.append(
            {
                "number": str(tx.number) if tx.number else "—",
                "type_label": tx.get_tx_type_display(),
                "party_name": tx.party.name if tx.party_id else "—",
                "effective_date": tx.effective_date,
                "amount_rial": tx.amount_rial,
                "status": tx.status,
                "status_label": tx.get_status_display(),
                "url": reverse("treasury:tx_detail", args=[tx.id]),
            }
        )
    recent_docs.sort(key=lambda d: (d["effective_date"], d["number"]), reverse=True)

    return {
        "fy": fy,
        "kpis": kpis,
        "cash_bank_total": (kpis["cash_balance"] + kpis["bank_balance"]) if kpis else 0,
        "today_sales_count": today_sales_count,
        "recent_docs": recent_docs[:8],
    }


class ReportingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.reporting"
    verbose_name = "گزارش‌ها"

    def ready(self) -> None:
        from apps.core.services import register_dashboard_provider
        from apps.ledger.services import register_source_parity_checker
        from apps.reporting.integrity import assert_source_parity

        register_source_parity_checker(assert_source_parity)
        register_dashboard_provider(_reporting_dashboard_provider)

"""URL routes for reporting app."""

from django.urls import path

from apps.reporting import views

app_name = "reporting"

urlpatterns = [
    path("", views.report_hub_view, name="hub"),
    path("dashboard/", views.dashboard_view, name="dashboard"),
    path("parties/", views.party_reports_view, name="parties"),
    path("parties/<int:party_id>/statement/print/", views.party_statement_print_view, name="party_statement_print"),
    path("sales-purchase/", views.sales_purchase_report_view, name="sales_purchase"),
    path("inventory/", views.inventory_reports_view, name="inventory"),
    path("cash-bank/", views.cash_bank_report_view, name="cash_bank"),
    path("management/", views.management_reports_view, name="management"),
    path("reconciliation/", views.reconciliation_report_view, name="reconciliation"),
    path("imports/", views.import_workflow_view, name="imports"),
    path("imports/template/", views.import_template_view, name="import_template"),
    path("export/", views.portable_export_view, name="portable_export"),
    path("fiscal-years/<int:fy_id>/close/", views.fiscal_year_close_view, name="fiscal_year_close"),
]

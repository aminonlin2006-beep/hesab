"""URL routes for reporting app."""

from django.urls import path

from apps.reporting import contra_balances, history_views, invoice_profit, item_performance, modian, tax_labels, views, yoy_comparison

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
    path("contra-balances/", contra_balances.contra_balances_view, name="contra_balances"),
    path("invoice-profit/", invoice_profit.invoice_profit_view, name="invoice_profit"),
    path("item-performance/", item_performance.item_performance_view, name="item_performance"),
    path("tax-labels/", tax_labels.tax_label_report_view, name="tax_labels"),
    path("modian-queue/", modian.modian_queue_view, name="modian_queue"),
    path("yoy-comparison/", yoy_comparison.yoy_comparison_view, name="yoy_comparison"),
    path("imports/", views.import_workflow_view, name="imports"),
    path("imports/template/", views.import_template_view, name="import_template"),
    path("imports/history/", history_views.history_import_view, name="history_import"),
    path("imports/history/sample/", history_views.history_template_view, name="history_template"),
    path("export/", views.portable_export_view, name="portable_export"),
    path("fiscal-years/<int:fy_id>/close/", views.fiscal_year_close_view, name="fiscal_year_close"),
    path("pickers/search/", views.global_search_view, name="global_search"),
    path("pickers/accounts/", views.account_search_view, name="account_search"),
    path("pickers/parties/", views.report_party_search_view, name="report_party_search"),
]

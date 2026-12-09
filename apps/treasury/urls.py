from django.urls import path

from apps.treasury import cash_count, cheque_views, multi_pay, opening_views, party_adjustment_views, tx_forms, views

app_name = "treasury"

urlpatterns = [
    path("accounts/", views.financial_account_list_view, name="account_list"),
    path("accounts/<int:account_id>/turnover/", views.financial_account_turnover_view, name="account_turnover"),
    path("accounts/<int:account_id>/turnover/print/", views.financial_account_turnover_print_view, name="account_turnover_print"),
    path("opening/", opening_views.opening_balance_view, name="opening_balance"),
    path("transactions/", views.cash_tx_list_view, name="tx_list"),
    path("transactions/new/", tx_forms.cash_tx_create_view, name="tx_create"),
    path("transactions/<int:tx_id>/", views.cash_tx_detail_view, name="tx_detail"),
    path("transactions/<int:tx_id>/print/", views.cash_tx_print_view, name="tx_print"),
    path("transactions/<int:tx_id>/allocate/", views.cash_tx_allocate_view, name="tx_allocate"),
    path("transactions/<int:tx_id>/reverse/", views.cash_tx_reverse_view, name="tx_reverse"),
    path("allocations/<int:alloc_id>/release/", views.allocation_release_view, name="allocation_release"),
    path("return-credit/<int:invoice_id>/allocate/", views.return_allocate_view, name="return_allocate"),
    path("cash-sale/", views.cash_sale_create_view, name="cash_sale"),
    path("party-adjustments/", party_adjustment_views.party_adjustment_list_view, name="party_adjustment_list"),
    path("party-adjustments/new/", party_adjustment_views.party_adjustment_create_view, name="party_adjustment_create"),
    path("party-adjustments/<int:adj_id>/", party_adjustment_views.party_adjustment_detail_view, name="party_adjustment_detail"),
    path("party-adjustments/<int:adj_id>/reverse/", party_adjustment_views.party_adjustment_reverse_view, name="party_adjustment_reverse"),
    # Batch 5-B
    path("cheques/", cheque_views.cheque_list_view, name="cheque_list"),
    path("cheques/new/", cheque_views.cheque_create_view, name="cheque_create"),
    path("cheques/<int:cheque_id>/", cheque_views.cheque_detail_view, name="cheque_detail"),
    path("cheques/<int:cheque_id>/print/", cheque_views.cheque_print_view, name="cheque_print"),
    path("cheques/<int:cheque_id>/action/", cheque_views.cheque_action_view, name="cheque_action"),
    path("cheques/<int:cheque_id>/undo/", cheque_views.cheque_undo_view, name="cheque_undo"),
    path("cheques/<int:cheque_id>/allocate/", cheque_views.cheque_allocate_view, name="cheque_allocate"),
    path("multi/", multi_pay.multi_pay_view, name="multi_pay"),
    path("cash-counts/", cash_count.cash_count_list_view, name="cash_count_list"),
    path("cash-counts/<int:count_id>/reverse/", cash_count.cash_count_reverse_view, name="cash_count_reverse"),
    path("petty-cash/", cash_count.petty_cash_report_view, name="petty_cash"),
]

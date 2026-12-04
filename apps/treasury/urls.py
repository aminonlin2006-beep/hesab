from django.urls import path

from apps.treasury import opening_views, party_adjustment_views, tx_forms, views

app_name = "treasury"

urlpatterns = [
    path("accounts/", views.financial_account_list_view, name="account_list"),
    path("accounts/<int:account_id>/turnover/", views.financial_account_turnover_view, name="account_turnover"),
    path("opening/", opening_views.opening_balance_view, name="opening_balance"),
    path("transactions/", views.cash_tx_list_view, name="tx_list"),
    path("transactions/new/", tx_forms.cash_tx_create_view, name="tx_create"),
    path("transactions/preflight/", views.cash_tx_preflight_view, name="tx_preflight"),
    path("transactions/<int:tx_id>/", views.cash_tx_detail_view, name="tx_detail"),
    path("transactions/<int:tx_id>/allocate/", views.cash_tx_allocate_view, name="tx_allocate"),
    path("transactions/<int:tx_id>/reverse/", views.cash_tx_reverse_view, name="tx_reverse"),
    path("allocations/<int:alloc_id>/release/", views.allocation_release_view, name="allocation_release"),
    path("return-credit/<int:invoice_id>/allocate/", views.return_allocate_view, name="return_allocate"),
    path("cash-sale/", views.cash_sale_create_view, name="cash_sale"),
    path("party-adjustments/", party_adjustment_views.party_adjustment_list_view, name="party_adjustment_list"),
    path("party-adjustments/new/", party_adjustment_views.party_adjustment_create_view, name="party_adjustment_create"),
    path("party-adjustments/<int:adj_id>/", party_adjustment_views.party_adjustment_detail_view, name="party_adjustment_detail"),
    path("party-adjustments/<int:adj_id>/reverse/", party_adjustment_views.party_adjustment_reverse_view, name="party_adjustment_reverse"),
]

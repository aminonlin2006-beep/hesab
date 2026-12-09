from django.urls import path

from apps.inventory import transfer_views, views

app_name = "inventory"

urlpatterns = [
    path("items/", views.item_list_view, name="item_list"),
    path("items/<int:item_id>/kardex/", views.item_kardex_view, name="item_kardex"),
    path("items/<int:item_id>/kardex/print/", views.item_kardex_print_view, name="kardex_print"),
    path("counts/", views.stock_count_list_view, name="stock_count_list"),
    path("counts/<int:count_id>/", views.stock_count_detail_view, name="stock_count_detail"),
    path("warehouses/", transfer_views.warehouse_list_view, name="warehouse_list"),
    path("transfers/", transfer_views.transfer_list_view, name="transfer_list"),
    path("transfers/<int:transfer_id>/", transfer_views.transfer_detail_view, name="transfer_detail"),
    path("transfers/<int:transfer_id>/reverse/", transfer_views.transfer_reverse_view, name="transfer_reverse"),
]

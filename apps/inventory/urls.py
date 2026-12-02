from django.urls import path

from apps.inventory import views

app_name = "inventory"

urlpatterns = [
    path("items/", views.item_list_view, name="item_list"),
    path("items/<int:item_id>/kardex/", views.item_kardex_view, name="item_kardex"),
    path("counts/", views.stock_count_list_view, name="stock_count_list"),
    path("counts/<int:count_id>/", views.stock_count_detail_view, name="stock_count_detail"),
]

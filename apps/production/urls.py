from django.urls import path

from apps.production import views

app_name = "production"

urlpatterns = [
    path("", views.order_list_view, name="order_list"),
    path("orders/new/", views.order_create_view, name="order_create"),
    path("orders/<int:order_id>/", views.order_detail_view, name="order_detail"),
    path("boms/", views.bom_list_view, name="bom_list"),
    path("boms/new/", views.bom_create_view, name="bom_create"),
    path("stations/", views.workstation_list_view, name="workstation_list"),
    path("mrp/", views.mrp_view, name="mrp"),
]

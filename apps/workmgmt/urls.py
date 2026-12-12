from django.urls import path

from apps.workmgmt import views

app_name = "workmgmt"

urlpatterns = [
    path("", views.plan_list_view, name="plan_list"),
    path("new/", views.plan_create_view, name="plan_create"),
    path("plans/<int:plan_id>/", views.plan_detail_view, name="plan_detail"),
    path("cost-report/", views.cost_report_view, name="cost_report"),
]

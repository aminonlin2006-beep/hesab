from django.urls import path

from apps.payroll import views

app_name = "payroll"

urlpatterns = [
    path("", views.run_list_view, name="run_list"),
    path("runs/<int:run_id>/", views.run_detail_view, name="run_detail"),
    path("runs/<int:run_id>/export/<str:kind>/", views.run_export_view, name="run_export"),
    path("workshop/", views.workshop_profile_view, name="workshop_profile"),
    path("parameters/", views.parameter_view, name="parameters"),
    path("employees/", views.employee_list_view, name="employee_list"),
    path("employees/new/", views.employee_create_view, name="employee_create"),
]

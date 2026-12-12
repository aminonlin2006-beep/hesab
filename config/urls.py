"""Root URL configuration for Hesabb."""

from django.contrib import admin
from django.urls import include, path

handler403 = "apps.core.views.permission_denied_view"

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("apps.core.urls")),
    path("ledger/", include("apps.ledger.urls")),
    path("inventory/", include("apps.inventory.urls")),
    path("commerce/", include("apps.commerce.urls")),
    path("treasury/", include("apps.treasury.urls")),
    path("reporting/", include("apps.reporting.urls")),
    path("payroll/", include("apps.payroll.urls")),
    path("production/", include("apps.production.urls")),
    path("work/", include("apps.workmgmt.urls")),
    path("assistant/", include("apps.assistant.urls")),
]

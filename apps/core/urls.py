"""URL routes for core app."""

from django.urls import path

from apps.core import attachments, dashboard_alerts, logo, reminders, views

app_name = "core"

urlpatterns = [
    path("", views.dashboard_view, name="dashboard"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("sessions/revoke/", views.revoke_sessions_view, name="revoke_sessions"),
    path("sessions/security/", views.session_security_view, name="session_security"),
    path("users/new/", views.member_create_view, name="member_create"),
    path("attachments/new/", attachments.attachment_upload_view, name="attachment_upload"),
    path("reminders/set/", reminders.reminder_set_view, name="reminder_set"),
    path("dashboard/alerts/dismiss/", dashboard_alerts.dashboard_alert_dismiss_view, name="dashboard_alert_dismiss"),
    path("attachments/<int:attachment_id>/", attachments.attachment_file_view, name="attachment_file"),
    path("attachments/<int:attachment_id>/delete/", attachments.attachment_delete_view, name="attachment_delete"),
    path("users/<int:membership_id>/", views.member_update_view, name="member_update"),
    path("businesses/", views.business_select_view, name="business_select"),
    path("settings/", views.business_settings_view, name="settings"),
    path("settings/mode/", views.business_mode_view, name="settings_mode"),
    path("settings/logo/", logo.business_logo_upload_view, name="settings_logo"),
    path("settings/logo/image/", logo.business_logo_file_view, name="business_logo"),
    path("audit/", views.audit_list_view, name="audit_list"),
]

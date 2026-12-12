"""URL routes for core app."""

from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy

from apps.core import attachments, dashboard_alerts, logo, reminders, views

app_name = "core"

urlpatterns = [
    path("", views.dashboard_view, name="dashboard"),
    path("sw.js", views.service_worker_view, name="service_worker"),
    path("offline/", views.offline_view, name="offline"),
    path("login/", views.login_view, name="login"),
    # Phase 3 (B-21): forgot password (email link, 3h validity).
    path("password-reset/", auth_views.PasswordResetView.as_view(
        template_name="core/password_reset.html",
        email_template_name="core/password_reset_email.txt",
        subject_template_name="core/password_reset_subject.txt",
        success_url=reverse_lazy("core:password_reset_done"),
    ), name="password_reset"),
    path("password-reset/done/", auth_views.PasswordResetDoneView.as_view(
        template_name="core/password_reset_done.html",
    ), name="password_reset_done"),
    path("reset/<uidb64>/<token>/", auth_views.PasswordResetConfirmView.as_view(
        template_name="core/password_reset_confirm.html",
        success_url=reverse_lazy("core:password_reset_complete"),
    ), name="password_reset_confirm"),
    path("reset/done/", auth_views.PasswordResetCompleteView.as_view(
        template_name="core/password_reset_complete.html",
    ), name="password_reset_complete"),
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

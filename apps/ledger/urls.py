"""URL routes for ledger app."""

from django.urls import path

from apps.ledger import views

app_name = "ledger"

urlpatterns = [
    path("accounts/", views.coa_list_view, name="coa_list"),
    path("fiscal-years/", views.fiscal_years_view, name="fiscal_years"),
    path("entries/", views.journal_entry_list_view, name="entry_list"),
    path("entries/new/", views.journal_entry_create_view, name="entry_create"),
    path("entries/<int:entry_id>/", views.journal_entry_detail_view, name="entry_detail"),
    path("entries/<int:entry_id>/post/", views.journal_entry_post_draft_view, name="entry_post"),
    path("entries/<int:entry_id>/reverse/", views.journal_entry_reverse_view, name="entry_reverse"),
    path("reports/journal/", views.general_journal_report_view, name="report_journal"),
    path("reports/turnover/", views.account_turnover_report_view, name="report_turnover"),
    path("reports/trial-balance/", views.trial_balance_report_view, name="report_trial_balance"),
]

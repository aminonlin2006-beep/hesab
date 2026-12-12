from django.urls import path

from apps.assistant import views

app_name = "assistant"

urlpatterns = [
    path("", views.draft_create_view, name="draft_create"),
    path("drafts/", views.draft_list_view, name="draft_list"),
    path("drafts/<int:draft_id>/", views.draft_detail_view, name="draft_detail"),
]

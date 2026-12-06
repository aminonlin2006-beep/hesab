from django.urls import path

from apps.commerce import last_price, public_links, views

app_name = "commerce"

urlpatterns = [
    path("parties/", views.party_list_view, name="party_list"),
    path("invoices/", views.invoice_list_view, name="invoice_list"),
    path("invoices/new/", views.invoice_create_view, name="invoice_create"),
    path("invoices/new/preview/", views.invoice_form_preview_view, name="invoice_form_preview"),
    path("pickers/parties/", views.party_search_view, name="party_search"),
    path("pickers/items/", views.item_search_view, name="item_search"),
    path("pickers/items/last-price/", last_price.item_last_price_view, name="item_last_price"),
    path("pickers/parties/new/", views.party_quick_create_view, name="party_quick_create"),
    path("pickers/items/new/", views.item_quick_create_view, name="item_quick_create"),
    path("invoices/<int:invoice_id>/", views.invoice_detail_view, name="invoice_detail"),
    path("invoices/<int:invoice_id>/preflight/", views.invoice_preflight_view, name="invoice_preflight"),
    path("invoices/<int:invoice_id>/post/", views.invoice_post_draft_view, name="invoice_post"),
    path("invoices/<int:invoice_id>/reverse/", views.invoice_reverse_view, name="invoice_reverse"),
    path("invoices/<int:invoice_id>/return/", views.invoice_return_create_view, name="invoice_return"),
    path("invoices/<int:invoice_id>/print/", views.invoice_print_view, name="invoice_print"),
    path("public-links/new/", public_links.public_link_create_view, name="public_link_create"),
    path("public-links/<int:link_id>/revoke/", public_links.public_link_revoke_view, name="public_link_revoke"),
    path("p/<str:token>/", public_links.public_document_view, name="public_document"),
    path("p/<str:token>/logo/", public_links.public_logo_view, name="public_logo"),
]

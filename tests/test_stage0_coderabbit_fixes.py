"""Render tests for CodeRabbit PR #3 findings 4 and 6 (stage 0 hardening).

- Finding 4: the preset-note buttons in the party adjustment form had a
  stray quote (data-hesabb-fill-note") so the delegated listener in
  hesabb_forms.js could never match them and the buttons were dead.
- Finding 6: the standalone print documents (invoice + party statement)
  never loaded hesabb_forms.js, so their data-hesabb-print buttons were
  dead since the inline onclick="window.print()" was removed.
"""

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _adj_env
from tests.test_phase5c_lists import _cash_env, _sale


@pytest.mark.django_db
def test_party_adjustment_form_fill_note_buttons_are_selectable(client, manager_user):
    biz, customer, contra = _adj_env(manager_user)
    client.force_login(manager_user)
    html = client.get(reverse("treasury:party_adjustment_create")).content.decode()
    assert "data-hesabb-fill-note" in html
    assert 'data-hesabb-fill-note"' not in html


@pytest.mark.django_db
def test_standalone_print_documents_load_the_print_handler(client, manager_user):
    biz, customer, service, cash, bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user)
    client.force_login(manager_user)
    printed = client.get(reverse("commerce:invoice_print", args=[inv.id])).content.decode()
    assert "data-hesabb-print" in printed
    # Static files are hashed (ManifestStaticFilesStorage), so match the
    # prefix, not the literal filename.
    assert "/static/js/hesabb_forms." in printed
    statement = client.get(
        reverse("reporting:party_statement_print", args=[customer.id])
    ).content.decode()
    assert "data-hesabb-print" in statement
    assert "/static/js/hesabb_forms." in statement

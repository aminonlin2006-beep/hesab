"""Regression tests for the 8 CI failures on gem/ui1 (run 48047921854).

Root causes fixed here, without touching protected files:
- fa_jalali_datetime raised TypeError when a ledger report has no
  generated_at key (template passes '' for the missing key).
- _filters.html referenced gp_rep, which is absent/None on party reports.
- The skip link rendered on public (no-login) pages, and the desktop
  header <h1> had been changed to a <div>.
"""

from __future__ import annotations

import datetime

import pytest
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env


def _login(client, user, biz):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()


def test_fa_jalali_datetime_accepts_missing_value():
    from apps.core.templatetags.hesabb_tags import fa_jalali_datetime

    assert fa_jalali_datetime(None) == "—"
    assert fa_jalali_datetime("") == "—"
    assert fa_jalali_datetime("not-a-date") == "—"
    assert "۱۴۰۵" in fa_jalali_datetime(datetime.datetime(2026, 12, 8, 13, 48))


@pytest.mark.django_db
def test_journal_and_trial_balance_render_without_generated_at(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    for name in ("ledger:report_journal", "ledger:report_trial_balance"):
        resp = client.get(reverse(name))
        assert resp.status_code == 200
        assert "تهیه‌شده در" in resp.content.decode("utf-8")


@pytest.mark.django_db
def test_party_reports_render_without_gp_rep(client, manager_user):
    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    resp = client.get(reverse("reporting:parties"), {"section": "statement", "party_id": customer.id})
    assert resp.status_code == 200


@pytest.mark.django_db
def test_sales_purchase_report_renders_with_date_filter(client, manager_user):
    """Run 48060129392: _filters.html raised VariableDoesNotExist for
    'statement' here, because sales/purchase pages have no statement var."""
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    resp = client.get(
        reverse("reporting:sales_purchase"),
        {"kind": "sales", "date_from": "1405/09/01"},
    )
    assert resp.status_code == 200
    assert "بازهٔ گزارش" in resp.content.decode("utf-8")

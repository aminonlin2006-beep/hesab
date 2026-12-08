"""Regression tests for the 8 CI failures on gem/ui1 (run 48047921854).

Root causes fixed here, without touching protected files:
- fa_jalali_datetime raised TypeError when a ledger report has no
  generated_at key (template passes '' for the missing key).
- _filters.html referenced gp_rep, which is absent/None on party reports.
- The skip link rendered on public (no-login) pages, and the desktop
  header <h1> had been changed to a <div>.
- Run 48064757082 (4 failed): the _filters.html "بازهٔ گزارش" line used
  {% firstof ... as eff %}, but firstof renders the value to a string
  first ("Nov. 22, 2026"), so fa_jalali got a str instead of a date and
  raised TypeError. Fixed with {% if %}/{% elif %} (keeps the date
  object, skips missing variables) plus a fa_jalali that never raises.
- Staging fix: ledger reports set no generated_at, so the header showed
  "تهیه‌شده در —". The span is now hidden when generated_at is absent
  (see test_journal_and_trial_balance_hide_generated_at, which replaces
  the old assertion that the span was present with a dash).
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
def test_journal_and_trial_balance_hide_generated_at(client, manager_user):
    """Staging fix: ledger reports set no generated_at. The header used to
    render "تهیه‌شده در —" (a dash); now the span is hidden entirely.
    This replaces the old assertion that the span was present."""
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    for name in ("ledger:report_journal", "ledger:report_trial_balance", "ledger:report_turnover"):
        resp = client.get(reverse(name))
        assert resp.status_code == 200
        assert "تهیه‌شده در" not in resp.content.decode("utf-8")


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


def test_fa_jalali_never_raises_on_non_date_values():
    """Run 48064757082: {% firstof %} stringified the date to
    "Nov. 22, 2026" before fa_jalali saw it. A template filter must
    never raise on a non-date value."""
    import jdatetime

    from apps.core.templatetags.hesabb_tags import fa_jalali

    assert fa_jalali(datetime.date(2026, 11, 22)) == "۱۴۰۵/۰۹/۰۱"
    assert fa_jalali(datetime.datetime(2026, 11, 22, 13, 48)) == "۱۴۰۵/۰۹/۰۱"
    assert fa_jalali(jdatetime.date(1405, 9, 1)) == "۱۴۰۵/۰۹/۰۱"
    assert fa_jalali("1405/09/01") == "۱۴۰۵/۰۹/۰۱"
    assert fa_jalali("۱۴۰۵/۰۹/۰۱") == "۱۴۰۵/۰۹/۰۱"
    assert fa_jalali(None) == "—"
    assert fa_jalali("") == "—"
    assert fa_jalali("Nov. 22, 2026") == "—"
    assert fa_jalali("not-a-date") == "—"
    assert fa_jalali(123) == "—"


@pytest.mark.django_db
def test_report_range_shows_real_jalali_dates(client, manager_user):
    """Run 48064757082: the range line must show real Jalali dates,
    not "—" and not a 500, on both report shapes (sales has `report`,
    parties has `statement`/`balances` and no `report`)."""
    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    resp = client.get(
        reverse("reporting:sales_purchase"),
        {"kind": "sales", "date_from": "1405/09/01"},
    )
    assert resp.status_code == 200
    assert "بازهٔ گزارش: از ۱۴۰۵/۰۹/۰۱ تا ۱۴۰۵/۱۲/۲۹" in resp.content.decode("utf-8")

    resp = client.get(
        reverse("reporting:parties"),
        {"section": "statement", "party_id": customer.id, "date_from": "1405/01/01"},
    )
    assert resp.status_code == 200
    assert "بازهٔ گزارش: از ۱۴۰۵/۰۱/۰۱ تا ۱۴۰۵/۱۲/۲۹" in resp.content.decode("utf-8")

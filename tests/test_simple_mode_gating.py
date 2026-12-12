"""Server-side simple-mode lock: advanced views redirect to Settings.

Covers the gate in apps/core/simple_mode.py for every nav entry marked
"advanced": the whole «حسابداری» section (6 ledger views), «سایر دریافت و
پرداخت» (treasury tx_create with tx_type=free_cash_entry), «کنترل و تطبیق
حساب‌ها» and «حساب‌های خلاف ماهیت» (reporting). Non-advanced views stay open
in simple mode. PostgreSQL only; no existing test is touched.
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from apps.core.simple_mode import SIMPLE_MODE_LOCK_NOTE
from apps.core.types import jalali_to_gregorian
from apps.ledger.models import JournalEntry
from apps.ledger.services import JournalLineInput, create_draft_journal_entry, post_journal_entry
from apps.treasury.models import CashTransaction
from tests.test_phase5b_forms import _cash_env
from tests.test_ui1_ci_fixes import _login


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    """Pages render {% static %}; the clone has no collected manifest."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def _enable_simple(biz):
    biz.simple_mode = True
    biz.save(update_fields=["simple_mode"])
    return biz


def _free_cash_entry(biz, manager_user, bank):
    """A posted free cash entry (P-24), the copy source for the bypass test."""
    from apps.treasury.services import post_cash_transaction

    return post_cash_transaction(
        business=biz,
        tx_type=CashTransaction.TX_FREE_CASH_ENTRY,
        effective_date=jalali_to_gregorian("1405/09/12"),
        amount_rial=1_000_000,
        free_direction=CashTransaction.FREE_IN,
        financial_account=bank,
        contra_account="2105",
        actor=manager_user,
    )


# Every advanced nav entry resolved to its URL (see apps/core/navigation.py).
# Phase 5: read-only ledger pages open in simple mode; only write/advanced
# actions (manual journal, reconciliation diagnostics) stay locked.
ADVANCED_GET_URLS = [
    ("ledger:entry_create", {}),
    ("reporting:reconciliation", {}),
    ("reporting:contra_balances", {}),
]

READONLY_LEDGER_URLS = [
    "ledger:entry_list",
    "ledger:report_journal",
    "ledger:report_turnover",
    "ledger:report_trial_balance",
    "ledger:coa_list",
]


@pytest.mark.django_db
@pytest.mark.parametrize("url_name,query", ADVANCED_GET_URLS)
def test_advanced_views_redirect_to_settings_in_simple_mode(client, manager_user, url_name, query):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    url = reverse(url_name)
    if query:
        url = f"{url}?{query}"
    resp = client.get(url)
    assert resp.status_code == 302, url_name
    assert resp.url == reverse("core:settings"), url_name


@pytest.mark.django_db
@pytest.mark.parametrize("url_name,query", ADVANCED_GET_URLS + [(u, {}) for u in READONLY_LEDGER_URLS])
def test_advanced_views_open_when_simple_mode_is_off(client, manager_user, url_name, query):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    url = reverse(url_name)
    if query:
        url = f"{url}?{query}"
    resp = client.get(url)
    assert resp.status_code == 200, url_name


@pytest.mark.django_db
def test_trial_balance_opens_readonly_in_simple_mode(client, manager_user):
    # Phase 5 middle path: ledgers are readable in simple mode.
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.get(reverse("ledger:report_trial_balance"))
    assert resp.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("url_name", READONLY_LEDGER_URLS)
def test_readonly_ledger_pages_open_in_simple_mode(client, manager_user, url_name):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    assert client.get(reverse(url_name)).status_code == 200, url_name


@pytest.mark.django_db
def test_manual_journal_redirect_shows_lock_note(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.get(reverse("ledger:entry_create"), follow=True)
    assert resp.status_code == 200
    assert resp.redirect_chain[-1][0] == reverse("core:settings")
    assert SIMPLE_MODE_LOCK_NOTE in resp.content.decode()


@pytest.mark.django_db
def test_free_cash_entry_form_is_locked_in_simple_mode(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.get(reverse("treasury:tx_create"), {"tx_type": "free_cash_entry"})
    assert resp.status_code == 302
    assert resp.url == reverse("core:settings")


@pytest.mark.django_db
def test_other_tx_types_stay_open_in_simple_mode(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.get(reverse("treasury:tx_create"), {"tx_type": "receipt"})
    assert resp.status_code == 200


@pytest.mark.django_db
def test_free_cash_entry_form_opens_when_simple_mode_is_off(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    resp = client.get(reverse("treasury:tx_create"), {"tx_type": "free_cash_entry"})
    assert resp.status_code == 200


@pytest.mark.django_db
def test_copy_of_free_cash_entry_is_locked_in_simple_mode(client, manager_user):
    # CodeRabbit PR #8 finding 1: ?copy=<free-entry>&tx_type=receipt rendered
    # the locked free-entry form in simple mode, because the lock was evaluated
    # on the requested type while the prefill overwrote the form's type.
    biz, _customer, _service, _cash, bank = _cash_env(manager_user)
    free_tx = _free_cash_entry(biz, manager_user, bank)
    _login(client, manager_user, biz)
    url = reverse("treasury:tx_create")
    query = {"copy": str(free_tx.pk), "tx_type": "receipt"}
    # Simple mode: the copy resolves to the free-entry type, so the lock applies.
    _enable_simple(biz)
    resp = client.get(url, query)
    assert resp.status_code == 302
    assert resp.url == reverse("core:settings")
    # Normal mode: the same request renders the copied free-entry form.
    biz.simple_mode = False
    biz.save(update_fields=["simple_mode"])
    resp = client.get(url, query)
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "سایر دریافت و پرداخت" in html  # the free-entry group, not receipt
    assert "free_cash_entry" in html  # the hidden tx_type field carries the copy


@pytest.mark.django_db
def test_manual_journal_post_is_blocked_in_simple_mode(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.post(reverse("ledger:entry_create"), {})
    assert resp.status_code == 302
    assert resp.url == reverse("core:settings")
    assert JournalEntry.objects.count() == 0


@pytest.mark.django_db
def test_free_cash_entry_post_is_blocked_in_simple_mode(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.post(reverse("treasury:tx_create"), {"tx_type": "free_cash_entry"})
    assert resp.status_code == 302
    assert resp.url == reverse("core:settings")
    assert CashTransaction.objects.count() == 0


@pytest.mark.django_db
def test_non_advanced_views_stay_open_in_simple_mode(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    # «سال مالی و بستن حساب‌ها» is a settings-section item, not advanced.
    assert client.get(reverse("ledger:fiscal_years")).status_code == 200
    assert client.get(reverse("core:dashboard")).status_code == 200


def _draft_entry(biz, manager_user):
    """A balanced manual (P-21) draft, same shape as T-14."""
    return create_draft_journal_entry(
        business=biz,
        effective_date=jalali_to_gregorian("1405/05/10"),
        description="پیش‌نویس هزینه تبلیغات",
        lines=[
            JournalLineInput(account="6107", debit=1_500_000),
            JournalLineInput(account="2103", credit=1_500_000),
        ],
        actor=manager_user,
    )


def _posted_entry(biz, manager_user):
    draft = _draft_entry(biz, manager_user)
    return post_journal_entry(
        business=biz,
        effective_date=jalali_to_gregorian("1405/05/10"),
        description="هزینه اداری مرداد",
        lines=[
            JournalLineInput(account="6107", debit=1_500_000),
            JournalLineInput(account="2103", credit=1_500_000),
        ],
        actor=manager_user,
        draft_entry=draft,
    )


@pytest.mark.django_db
def test_entry_detail_opens_readonly_in_simple_mode(client, manager_user):
    # Phase 5: viewing an entry is read-only; posting/reversing stay locked
    # (covered below) and the write buttons are hidden.
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    draft = _draft_entry(biz, manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.get(reverse("ledger:entry_detail", args=[draft.pk]))
    assert resp.status_code == 200
    assert "ثبت قطعی پیش‌نویس" not in resp.content.decode()


@pytest.mark.django_db
def test_entry_detail_opens_when_simple_mode_is_off(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    draft = _draft_entry(biz, manager_user)
    _login(client, manager_user, biz)
    assert client.get(reverse("ledger:entry_detail", args=[draft.pk])).status_code == 200


@pytest.mark.django_db
def test_entry_post_is_blocked_in_simple_mode(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    draft = _draft_entry(biz, manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.post(reverse("ledger:entry_post", args=[draft.pk]), {})
    assert resp.status_code == 302
    assert resp.url == reverse("core:settings")
    draft.refresh_from_db()
    assert draft.status == JournalEntry.STATUS_DRAFT
    assert draft.number is None


@pytest.mark.django_db
def test_entry_post_works_when_simple_mode_is_off(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    draft = _draft_entry(biz, manager_user)
    _login(client, manager_user, biz)
    resp = client.post(reverse("ledger:entry_post", args=[draft.pk]), {})
    assert resp.status_code == 302
    assert resp.url == reverse("ledger:entry_detail", args=[draft.pk])
    draft.refresh_from_db()
    assert draft.status == JournalEntry.STATUS_POSTED
    assert draft.number is not None


@pytest.mark.django_db
def test_entry_reverse_is_blocked_in_simple_mode(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    posted = _posted_entry(biz, manager_user)
    _enable_simple(biz)
    _login(client, manager_user, biz)
    resp = client.post(
        reverse("ledger:entry_reverse", args=[posted.pk]),
        {"effective_date_jalali": "1405/05/11", "reason": "اشتباه ثبت"},
    )
    assert resp.status_code == 302
    assert resp.url == reverse("core:settings")
    assert JournalEntry.objects.filter(reversed_entry=posted).count() == 0
    posted.refresh_from_db()
    assert posted.status == JournalEntry.STATUS_POSTED


@pytest.mark.django_db
def test_entry_reverse_works_when_simple_mode_is_off(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    posted = _posted_entry(biz, manager_user)
    _login(client, manager_user, biz)
    resp = client.post(
        reverse("ledger:entry_reverse", args=[posted.pk]),
        {"effective_date_jalali": "1405/05/11", "reason": "اشتباه ثبت"},
    )
    assert resp.status_code == 302
    reversal = JournalEntry.objects.filter(reversed_entry=posted).get()
    assert resp.url == reverse("ledger:entry_detail", args=[reversal.pk])
    assert reversal.status == JournalEntry.STATUS_POSTED
    posted.refresh_from_db()
    assert posted.status == JournalEntry.STATUS_REVERSED

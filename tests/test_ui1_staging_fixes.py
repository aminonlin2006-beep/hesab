"""Regression tests for the staging browser test of gem/ui1 (2026-12-08).

Failures found on staging (desktop 1920x1000, http://194.60.231.142.nip.io/):
1. Share buttons dead: on HTTP neither navigator.share nor
   navigator.clipboard exists, so hesabbShare fell through to
   window.prompt (auto-dismissed by automated browsers, poor UX).
   Fixed with an in-page share dialog (textarea + execCommand copy).
2. No toast ever appeared: hesabbToast was only called on error paths.
   Downloads first toasted on focus-restore, but a download navigation
   does not blur the window in Chrome, so the focus handler never fired
   and the 10s fallback restored silently (staging re-test 2026-12-08:
   clicked twice, restored, no toast). Downloads are now fetched: a 2xx
   non-HTML response proves the file arrived, so the toast fires once
   then; failures restore silently. The focus handler stays as a
   fallback for downloads that bypass fetch. See
   tests/test_ui1_download_toast.py for the behaviour tests.
3. Ledger reports showed "تهیه‌شده در —": _report_header.html rendered
   the span unconditionally although ledger reports set no generated_at.
   The span is now hidden when generated_at is absent (template only;
   apps/ledger/ is protected).
4. Invoice-form combobox: reproduced against the live-data dump — the
   backend is correct (item search for «انگور» returns انگور پاکت; no
   party named «احمد رضایی» exists in the data, so that search is
   correctly empty). Hardened the client instead: the empty state now
   shows «در حال جست‌وجو…» while a lookup is in flight (instead of a
   stale «پیدا نشد»), and a failed lookup keeps the previous results
   instead of clearing them to an empty list.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from django.conf import settings
from django.urls import reverse

from tests.test_phase5b_forms import _cash_env
from tests.test_phase5c_lists import _sale

JS_PATH = Path(settings.BASE_DIR) / "static" / "js" / "hesabb_forms.js"


def _login(client, user, biz):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()


def _js() -> str:
    return JS_PATH.read_text(encoding="utf-8")


# ------------------------------------------------------------------ 1. share


@pytest.mark.django_db
def test_share_buttons_render_with_text(client, manager_user):
    """Invoice «ارسال» and party-statement «ارسال مانده» render with the
    share text and the hesabbShare handler (the buttons were dead on
    staging because the handler fell through to window.prompt)."""
    biz, customer, service, _cash, _bank = _cash_env(manager_user)
    inv = _sale(biz, customer, service, manager_user)
    _login(client, manager_user, biz)

    html = client.get(reverse("commerce:invoice_detail", args=[inv.id])).content.decode("utf-8")
    assert 'onclick="hesabbShare(this)"' in html
    assert "data-share-text=" in html
    assert "ارسال" in html

    html = client.get(
        reverse("reporting:parties"),
        {"section": "statement", "party_id": customer.id},
    ).content.decode("utf-8")
    assert "ارسال مانده" in html
    assert 'onclick="hesabbShare(this)"' in html
    assert "data-share-text=" in html


def test_share_fallback_is_in_page_dialog_not_prompt():
    """On HTTP there is no navigator.share / navigator.clipboard, so the
    fallback must be the in-page dialog — never window.prompt."""
    import re

    src = _js()
    code = re.sub(r"//.*", "", src)
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    assert "hesabb-share-dialog" in src
    assert "execCommand('copy')" in src
    assert "window.prompt(" not in code
    proc = subprocess.run(["node", "--check", str(JS_PATH)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# ------------------------------------------------------------------ 2. toast


def test_download_restore_toasts_once():
    """A download has no Django-messages banner, so the confirmed
    download toasts once. The toast text lives in one constant
    (DOWNLOAD_DONE_MSG) used by both the fetch-success path — the
    primary signal, since a download navigation does not blur the
    window in Chrome and the old focus-only toast never fired — and
    the focus-restore fallback. The 10s fallback restores silently:
    no signal, no toast."""
    src = _js()
    assert "فایل دانلود شد." in src
    assert src.count("فایل دانلود شد.") == 1
    assert "DOWNLOAD_DONE_MSG" in src
    assert "downloadViaFetch" in src
    assert src.count("hesabbToast(DOWNLOAD_DONE_MSG") == 2


# ------------------------------------------------------------------ 3. report header


@pytest.mark.django_db
def test_reporting_pages_show_generated_at(client, manager_user):
    """Reporting dicts set generated_at (via _report_meta), so the header
    keeps showing a real Jalali time — never a dash."""
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    html = client.get(
        reverse("reporting:sales_purchase"),
        {"kind": "sales", "date_from": "1405/09/01"},
    ).content.decode("utf-8")
    assert "تهیه‌شده در" in html
    assert "تهیه‌شده در —" not in html


# ------------------------------------------------------------------ 4. combobox


@pytest.mark.django_db
def test_party_picker_search(client, manager_user):
    """The picker is backend-driven: a matching name returns the party,
    and a name that does not exist returns an empty list (no such party
    named «احمد رضایی» exists in the data, so q=احمد is correctly [])."""
    biz, customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    url = reverse("commerce:party_search")
    names = [p["name"] for p in client.get(url, {"q": "مشتری", "role": "customer"}).json()["results"]]
    assert customer.name in names
    assert client.get(url, {"q": "احمد", "role": "customer"}).json()["results"] == []
    assert client.get(url, {"q": "", "role": "customer"}).json()["results"]


@pytest.mark.django_db
def test_item_picker_search(client, manager_user):
    """The exact report query: q=انگور must return انگور پاکت."""
    from apps.inventory.models import Item
    from apps.inventory.services import create_item

    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    grape = create_item(
        business=biz, item_type=Item.TYPE_GOODS, code="GR-1", name="انگور پاکت", actor=manager_user
    )
    _login(client, manager_user, biz)

    url = reverse("commerce:item_search")
    names = [i["name"] for i in client.get(url, {"q": "انگور", "type": "sales"}).json()["results"]]
    assert "انگور پاکت" in names
    assert grape.id in [i["id"] for i in client.get(url, {"q": "انگور پاکت", "type": "sales"}).json()["results"]]
    assert client.get(url, {"q": "ناموجود", "type": "sales"}).json()["results"] == []
    assert client.get(url, {"q": "", "type": "sales"}).json()["results"]


@pytest.mark.django_db
def test_invoice_form_shows_searching_state(client, manager_user):
    """The empty state distinguishes 'still searching' from 'not found',
    so a slow lookup never looks like a missing person/item."""
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)

    html = client.get(reverse("commerce:invoice_create"), {"type": "sales"}).content.decode("utf-8")
    assert "در حال جست‌وجو" in html
    assert "شخصی پیدا نشد." in html
    assert "کالایی پیدا نشد." in html

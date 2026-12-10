"""Design audit F1 — one primary-button colour (brand blue).

Decision (Amin delegated the choice): the primary action colour is
``brand-600`` blue; emerald green stays only for genuine success/confirm
semantic states (status badges, ok-boxes, positive amounts).

So: no template may use ``bg-emerald-700`` / ``hover:bg-emerald-800`` on a
primary button any more, and the semantic green usages must still be there.
PostgreSQL only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from django.urls import reverse

from tests.test_ui_redesign_phase4 import _assert_element, _env


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    """Pages render {% static %}; the clone has no collected manifest."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def _templates_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "templates"


def test_no_emerald_primary_buttons_in_templates():
    """F1: no ``bg-emerald-700`` / ``hover:bg-emerald-800`` left in templates."""
    templates = _templates_dir()
    assert templates.is_dir()
    offenders = []
    for path in sorted(templates.rglob("*.html")):
        text = path.read_text()
        if "bg-emerald-700" in text or "hover:bg-emerald-800" in text:
            offenders.append(str(path.relative_to(templates)))
    assert offenders == [], f"emerald primary buttons remain in: {offenders}"


def test_semantic_green_usages_are_kept_in_templates():
    """F1: success/confirm semantic green must NOT have been stripped."""
    text = (_templates_dir() / "ledger" / "coa_list.html").read_text()
    assert "bg-emerald-100" in text and "text-emerald-800" in text  # «فعال» badge
    close = (_templates_dir() / "reporting" / "fiscal_year_close.html").read_text()
    assert "border-emerald-200 bg-emerald-50" in close  # checklist ok-boxes
    recon = (_templates_dir() / "reporting" / "reconciliation.html").read_text()
    assert "border-emerald-300 bg-emerald-50" in recon  # all-reconciled box


def _get(client, name, *args, **kwargs):
    query = kwargs.pop("query", "")
    resp = client.get(reverse(name, args=args) + query)
    assert resp.status_code == 200, resp.content.decode()[:600]
    return resp


@pytest.mark.django_db
def test_primary_buttons_are_brand_blue(client, manager_user):
    login = _get(client, "core:login").content.decode()
    _assert_element(login, "button", "ورود", "bg-brand-600", "hover:bg-brand-700", "text-white")
    _env(client, manager_user)
    sales = _get(client, "commerce:invoice_list", query="?type=sales").content.decode()
    _assert_element(sales, "a", "+ فاکتور فروش", "bg-brand-600", "hover:bg-brand-700", "text-white")
    txs = _get(client, "treasury:tx_list").content.decode()
    _assert_element(txs, "a", "+ دریافت", "bg-brand-600", "hover:bg-brand-700", "text-white")
    settings = _get(client, "core:settings").content.decode()
    _assert_element(
        settings, "button", "ذخیره تنظیمات", "bg-brand-600", "hover:bg-brand-700", "text-white"
    )


@pytest.mark.django_db
def test_active_badge_keeps_semantic_green(client, manager_user):
    _env(client, manager_user)
    coa = _get(client, "ledger:coa_list").content.decode()
    assert "bg-emerald-100" in coa and "text-emerald-800" in coa  # «فعال» badge

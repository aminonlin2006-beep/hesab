"""UI redesign phase 3 — MENU BUNDLE (audit §1, §5.3 step 3).

Delivered as a FILE, not committed: apps/core/navigation.py is
PROTECTED (ci_guard), and this bundle only lands after Amin's single
batched approval at the end of the project (order 2026-12-09 18:10).
Apply phase3-menu-protected.diff + phase3-menu-feature.diff first,
then copy this file to tests/ and run it.

Covers: section order by daily frequency, duplicate-report removal
(reference links «گزارش ←»), the new «ابزارها» section, the trimmed
«تنظیمات», return renames, and the locked «حسابداری» section in
«حالت ساده» (visible greyed, with the reason, clicking goes to
Settings). PostgreSQL only; no existing test is touched.

KNOWN conflicts with existing tests (deliberate spec changes — the
existing tests pin the OLD menu and need one-line updates at the
final PR, they are NOT edited here):
- test_phase5a_ui.py::test_navigation_urls pins len(NAV_SECTIONS) == 9
  (now 10 with «ابزارها»).
- test_phase5a_ui.py::test_active_nav_item_uses_query_params pins the
  active label «برگشت از فروش» (now «برگشت از فروش (انتخاب فاکتور)»).
- test_batch3.py::test_simple_mode_and_module_registry pins
  "accounting" not in simple-mode sections (now present, locked).
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from apps.core.navigation import NAV_SECTIONS, build_navigation_context
from apps.core.permissions import ALL_PERMISSIONS
from tests.test_phase5b_forms import _cash_env
from tests.test_ui1_ci_fixes import _login


@pytest.fixture(autouse=True)
def _plain_staticfiles(settings):
    """Pages render {% static %}; the clone has no collected manifest."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def _sections_by_id():
    return {s["id"]: s for s in NAV_SECTIONS}


def _labels(section_id):
    return [i["label"] for i in _sections_by_id()[section_id]["items"]]


# --- Order + duplicates -------------------------------------------------------

def test_section_order_follows_daily_frequency():
    assert [s["id"] for s in NAV_SECTIONS] == [
        "sales", "treasury", "stock", "people", "bank",
        "purchase", "reports", "accounting", "tools", "settings",
    ]


def test_no_duplicate_report_pages_only_marked_references():
    seen = set()
    for sec in NAV_SECTIONS:
        for item in sec["items"]:
            key = (item["url_name"], item.get("query") or "")
            assert key not in seen, f"duplicate nav entry: {key}"
            seen.add(key)
    assert "گزارش فروش ←" in _labels("sales")
    assert "گزارش خرید ←" in _labels("purchase")
    assert "گزارش فروش" not in _labels("sales")
    assert "گزارش خرید" not in _labels("purchase")
    assert "کالا و انبار" not in _labels("reports")


def test_tools_section_holds_the_moved_items_and_settings_is_trimmed():
    assert _labels("tools") == [
        "اطلاعات اول دوره",
        "ورود اطلاعات از اکسل",
        "انتقال از برنامهٔ دیگر",
        "پشتیبان‌گیری",
        "سوابق فعالیت کاربران",
    ]
    assert _labels("settings") == [
        "اطلاعات کسب‌وکار",
        "سال مالی و بستن حساب‌ها",
        "کاربران و دسترسی‌ها",
    ]


def test_return_items_renamed_to_picker_labels():
    from apps.core.navigation import QUICK_SHEET_ACTIONS

    assert "برگشت از فروش (انتخاب فاکتور)" in _labels("sales")
    assert "برگشت از خرید (انتخاب فاکتور)" in _labels("purchase")
    assert "برگشت از فروش" not in _labels("sales")
    assert "برگشت از خرید" not in _labels("purchase")
    assert "برگشت از فروش (انتخاب فاکتور)" in [q["label"] for q in QUICK_SHEET_ACTIONS]


# --- Locked accounting section in simple mode ---------------------------------

def _simple_ctx(manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    biz.simple_mode = True
    biz.save(update_fields=["simple_mode"])
    return biz, build_navigation_context(set(ALL_PERMISSIONS), business=biz)


@pytest.mark.django_db
def test_accounting_section_readonly_in_simple_mode(manager_user):
    # Phase 5: ledgers readable in simple mode; only «سند دستی» stays locked.
    biz, ctx = _simple_ctx(manager_user)
    sec = {s["id"]: s for s in ctx["nav_sections"]}["accounting"]
    assert "locked" not in sec
    assert [i["label"] for i in sec["items"]] == [
        "اسناد حسابداری", "سند دستی", "دفتر روزنامه",
        "دفتر کل", "تراز آزمایشی", "جدول حساب‌ها",
    ]
    by_label = {i["label"]: i for i in sec["items"]}
    assert by_label["سند دستی"]["locked"] is True
    assert by_label["سند دستی"]["url"] == reverse("core:settings")
    assert "حالت ساده" in by_label["سند دستی"]["lock_note"]
    for label in ["اسناد حسابداری", "دفتر روزنامه", "دفتر کل", "تراز آزمایشی", "جدول حساب‌ها"]:
        assert not by_label[label].get("locked"), label
        assert by_label[label]["url"] != reverse("core:settings"), label


@pytest.mark.django_db
def test_accounting_section_is_normal_when_simple_mode_is_off(manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    ctx = build_navigation_context(set(ALL_PERMISSIONS), business=biz)
    sec = {s["id"]: s for s in ctx["nav_sections"]}["accounting"]
    assert "locked" not in sec
    assert sec["items"][0]["url"] == reverse("ledger:entry_list")


@pytest.mark.django_db
def test_dashboard_shows_locked_accounting_with_note_in_simple_mode(client, manager_user):
    biz, _ctx = _simple_ctx(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode()
    assert "حسابداری" in html
    assert "با خاموش‌کردن حالت ساده در تنظیمات فعال می‌شود" in html
    assert reverse("core:settings") in html


@pytest.mark.django_db
def test_dashboard_tiles_follow_menu_order(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    html = client.get(reverse("core:dashboard")).content.decode()
    positions = [html.index(f'id="section-{sid}"') for sid in
                 ("sales", "treasury", "stock", "people", "bank",
                  "purchase", "reports", "accounting", "tools", "settings")]
    assert positions == sorted(positions)


@pytest.mark.django_db
def test_every_nav_item_still_resolves_and_returns_200(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    for section in NAV_SECTIONS:
        for item in section["items"]:
            url = reverse(item["url_name"])
            if item.get("query"):
                url = f"{url}?{item['query']}"
            resp = client.get(url)
            assert resp.status_code == 200, f"{section['id']} -> {item['label']} ({url})"


@pytest.mark.django_db
def test_moved_pages_use_the_tools_section(client, manager_user):
    biz, _customer, _service, _cash, _bank = _cash_env(manager_user)
    _login(client, manager_user, biz)
    for url_name in ("treasury:opening_balance", "reporting:history_import", "core:audit_list"):
        html = client.get(reverse(url_name)).content.decode()
        assert "ابزارها" in html, url_name

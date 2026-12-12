"""Phase 18: print-everywhere audit + installable PWA.

Print: every accounting list/document/report page carries a print
affordance (shared button, standalone print view link, or report
filter ?print=1 link). PWA: manifest with icons, root-scoped service
worker caching static assets only, offline fallback with no user data.
"""

import json
import pathlib
import re

import pytest
from django.contrib.staticfiles import finders
from django.urls import reverse

pytestmark = pytest.mark.django_db

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Pages that are not accounting documents: auth, entry forms, settings.
PRINT_EXEMPT = {
    "404.html", "core/403.html", "core/business_select.html",
    "core/login.html", "core/module_disabled.html",
    "core/password_reset.html", "core/password_reset_complete.html",
    "core/password_reset_confirm.html", "core/password_reset_done.html",
    "core/session_security.html", "core/settings.html",
    "commerce/invoice_form.html", "ledger/entry_form.html",
    "payroll/employee_form.html", "payroll/parameter_form.html",
    "payroll/workshop_profile.html", "production/bom_form.html",
    "production/order_form.html", "treasury/cheque_form.html",
    "treasury/multi_pay_form.html", "treasury/party_adjustment_form.html",
    "treasury/tx_form.html", "workmgmt/plan_form.html",
}


def _login(client, business, user):
    client.force_login(user)
    session = client.session
    session["active_business_id"] = business.id
    session.save()


def test_every_accounting_page_has_print_affordance():
    missing = []
    for path in sorted((ROOT / "templates").rglob("*.html")):
        rel = str(path.relative_to(ROOT / "templates"))
        text = path.read_text()
        if 'extends "base.html"' not in text or rel in PRINT_EXEMPT:
            continue
        if ("print_button" in text or "data-hesabb-print" in text
                or "_filters" in text or "_print'" in text or '_print"' in text):
            continue
        missing.append(rel)
    assert missing == []


def test_key_pages_render_print_button(client, business, manager_user):
    business.work_management_enabled = True
    business.save(update_fields=["work_management_enabled"])
    _login(client, business, manager_user)
    for name in ["payroll:run_list", "payroll:employee_list",
                 "production:order_list", "production:bom_list",
                 "workmgmt:plan_list", "workmgmt:cost_report"]:
        resp = client.get(reverse(name))
        assert resp.status_code == 200, name
        assert "data-hesabb-print" in resp.content.decode(), name


def test_manifest_is_installable():
    path = finders.find("manifest.webmanifest")
    manifest = json.loads(pathlib.Path(path).read_text())
    assert manifest["display"] == "standalone"
    assert manifest["scope"] == "/" and manifest["start_url"] == "/"
    sizes = {icon["sizes"] for icon in manifest["icons"]}
    assert {"192x192", "512x512"} <= sizes
    assert any(icon.get("purpose") == "maskable" for icon in manifest["icons"])
    for icon in manifest["icons"]:
        assert icon["src"].startswith("/static/")
        assert finders.find(icon["src"].removeprefix("/static/")), icon


def test_service_worker_root_scope_and_static_only(client):
    resp = client.get(reverse("core:service_worker"))
    assert resp.status_code == 200
    assert resp["Service-Worker-Allowed"] == "/"
    body = b"".join(resp.streaming_content).decode()
    assert "hesabb-static-" in body
    # Static-only caching: non-static GETs are never intercepted for
    # caching, and navigations are network-only with offline fallback.
    assert "STATIC_PREFIX" in body and "navigate" in body
    assert "/offline/" in body
    assert not re.search(r"cache\.put\(request.*navigate", body)


def test_offline_page_has_no_user_data(client):
    resp = client.get(reverse("core:offline"))
    assert resp.status_code == 200
    text = resp.content.decode()
    assert "اتصال اینترنت برقرار نیست" in text
    assert "csrf" not in text.lower()


def test_base_links_manifest_icons_and_root_sw(client, business, manager_user):
    _login(client, business, manager_user)
    resp = client.get(reverse("core:dashboard"))
    text = resp.content.decode()
    assert 'rel="manifest"' in text
    assert 'rel="apple-touch-icon"' in text
    assert 'name="theme-color"' in text
    assert 'data-sw-url="/sw.js"' in text
    assert "data-hesabb-install" in text

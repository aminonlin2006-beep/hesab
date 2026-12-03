"""Phase 5a TDD Red/Green Tests: navigation, permissions, jargon lint, static assets, SW cache."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.apps import apps as django_apps
from django.conf import settings
from django.urls import reverse

from apps.core.models import Business, BusinessMembership, Role
from apps.core.permissions import ROLE_MANAGER, ROLE_OPERATOR, ROLE_VIEWER
from apps.core.types import jalali_to_gregorian
from apps.ledger.services import create_fiscal_year, seed_default_coa
from apps.inventory.services import ensure_default_warehouse

BASE_DIR = Path(settings.BASE_DIR)


def _setup_ui_env(code: str, user, role_code: str, seeder=None):
    roles = Role.ensure_defaults()
    biz = Business.objects.create(name=f"کسب‌وکار {code}", code=code)
    seeder_user = seeder or user
    if seeder_user != user:
        BusinessMembership.objects.create(
            business=biz, user=seeder_user, role=roles[ROLE_MANAGER], is_active=True
        )
    BusinessMembership.objects.create(
        business=biz, user=user, role=roles[role_code], is_active=True
    )
    seed_default_coa(biz, seeder_user)
    create_fiscal_year(
        business=biz,
        name="۱۴۰۵",
        start_date=jalali_to_gregorian("1405/01/01"),
        end_date=jalali_to_gregorian("1405/12/29"),
        actor=seeder_user,
    )
    ensure_default_warehouse(biz)
    return biz


@pytest.mark.django_db
def test_navigation_urls(client, manager_user):
    """Every item in NAV_SECTIONS resolves via reverse() and returns 200 for manager."""
    from apps.core.navigation import NAV_SECTIONS

    biz = _setup_ui_env("p5a-nav", manager_user, ROLE_MANAGER)
    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    assert len(NAV_SECTIONS) == 9
    for section in NAV_SECTIONS:
        for item in section["items"]:
            url = reverse(item["url_name"])
            if item.get("query"):
                url = f"{url}?{item['query']}"
            resp = client.get(url)
            assert resp.status_code == 200, f"{section['id']} -> {item['label']} ({url}) returned {resp.status_code}"


@pytest.mark.django_db
def test_navigation_permissions(client, manager_user, operator_user, viewer_user):
    """Operator & Viewer see only permitted sections/items on dashboard."""
    biz_op = _setup_ui_env("p5a-op", operator_user, ROLE_OPERATOR, seeder=manager_user)
    client.force_login(operator_user)
    session = client.session
    session["active_business_id"] = biz_op.id
    session.save()

    html_op = client.get(reverse("core:dashboard")).content.decode("utf-8")
    for forbidden in ("سود و زیان", "ترازنامه", "کاردکس", "انبارگردانی", "برداشت و آوردهٔ مالک", "دفتر روزنامه", "تراز آزمایشی"):
        assert forbidden not in html_op, f"Operator should not see {forbidden!r}"

    biz_vw = _setup_ui_env("p5a-vw", viewer_user, ROLE_VIEWER, seeder=manager_user)
    client.force_login(viewer_user)
    session = client.session
    session["active_business_id"] = biz_vw.id
    session.save()

    html_vw = client.get(reverse("core:dashboard")).content.decode("utf-8")
    for forbidden in ("فاکتور فروش جدید", "ثبت هزینه", "ثبت سند جدید", "ثبت سریع"):
        assert forbidden not in html_vw, f"Viewer should not see {forbidden!r}"


def test_ui_jargon_lint():
    """Templates and model choice labels must not contain forbidden technical jargon."""
    forbidden = [
        "(P-",
        "P-0",
        "P-1",
        "P-2",
        "Preflight",
        "KPI",
        "allow_with_warning",
        "(block)",
        "ایمپورت",
        "Staged",
        "Portable",
        "ممیزی",
        "کدینگ",
        "قطعی‌سازی",
    ]
    exempt_for_rule_codes = {
        "templates/ledger/entry_detail.html",
        "templates/core/audit_list.html",
    }
    rule_code_tokens = {"(P-", "P-0", "P-1", "P-2"}

    violations: list[str] = []
    tpl_root = BASE_DIR / "templates"
    for path in sorted(tpl_root.rglob("*.html")):
        rel = path.relative_to(BASE_DIR).as_posix()
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            if rel in exempt_for_rule_codes and token in rule_code_tokens:
                continue
            if token in text:
                violations.append(f"{rel}: contains {token!r}")

    for model in django_apps.get_models():
        if not model._meta.app_label in {"core", "ledger", "inventory", "commerce", "treasury", "reporting"}:
            continue
        for field in model._meta.fields:
            for _, label in (field.choices or []):
                label_str = str(label)
                for token in forbidden:
                    if token in label_str:
                        violations.append(f"{model.__name__}.{field.name} choice {label_str!r}: contains {token!r}")

    assert not violations, "UI jargon violations:\n" + "\n".join(violations)


def test_static_assets_exist():
    """Every {% static '...' %} reference in templates must exist in static/."""
    static_re = re.compile(r"""\{%\s*static\s+['"]([^'"]+)['"]\s*%\}""")
    missing: list[str] = []
    tpl_root = BASE_DIR / "templates"
    for path in sorted(tpl_root.rglob("*.html")):
        rel = path.relative_to(BASE_DIR).as_posix()
        text = path.read_text(encoding="utf-8")
        for m in static_re.finditer(text):
            asset_rel = m.group(1)
            if not (BASE_DIR / "static" / asset_rel).exists():
                missing.append(f"{rel}: missing static/{asset_rel}")
    assert not missing, "Missing static assets:\n" + "\n".join(missing)


def test_fix21_manifest_storage_and_sw_version():
    """ManifestStaticFilesStorage enabled and sw.js cache name includes app version."""
    storages = getattr(settings, "STORAGES", {})
    backend = storages.get("staticfiles", {}).get("BACKEND", "")
    assert "ManifestStaticFilesStorage" in backend
    sw_text = (BASE_DIR / "static" / "sw.js").read_text(encoding="utf-8")
    app_ver = getattr(settings, "APP_VERSION", "")
    assert app_ver and app_ver in sw_text

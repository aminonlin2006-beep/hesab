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

    assert len(NAV_SECTIONS) == 10  # phase 3 (§1): «ابزارها» added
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


@pytest.mark.django_db
def test_navigation_filters_and_invoice_search(client, manager_user):
    from apps.commerce.models import Invoice, Party

    biz = _setup_ui_env("p5a-filters", manager_user, ROLE_MANAGER)
    customer = Party.objects.create(business=biz, name="مشتری نمونه")
    vendor = Party.objects.create(business=biz, name="تأمین‌کننده نمونه", is_customer=False, is_vendor=True)
    fy = biz.fiscal_years.get()
    draft = Invoice.objects.create(business=biz, fiscal_year=fy, party=customer,
                                   invoice_type=Invoice.TYPE_SALES, effective_date=fy.start_date,
                                   created_by=manager_user)
    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    invoices = reverse("commerce:invoice_list")
    parties = reverse("commerce:party_list")
    assert list(client.get(invoices, {"q": "مشتری نمونه"}).context["invoices"]) == [draft]
    assert not list(client.get(invoices, {"q": "بدون نتیجه"}).context["invoices"])
    picker = client.get(invoices, {"type": "sales", "pick": "return"})
    assert not list(picker.context["invoices"])
    assert "انتخاب فاکتور مرجع" in picker.content.decode()
    # Section 12-3: no role filter; persons are filtered by their single balance (drafts move nothing).
    assert vendor in client.get(parties, {"balance": "settled"}).context["parties"]
    assert vendor not in client.get(parties, {"balance": "debtor"}).context["parties"]
    assert customer not in client.get(parties, {"balance": "creditor"}).context["parties"]


def test_ui_jargon_lint():
    from tests.ui_jargon import _violations, find_violations

    violations = set(find_violations(BASE_DIR))
    for model in django_apps.get_models():
        if model._meta.app_label not in {"core", "ledger", "inventory", "commerce", "treasury", "reporting"}:
            continue
        for field in model._meta.fields:
            for _, label in field.flatchoices:
                violations.update(_violations(f"{model.__name__}.{field.name}", str(label)))
    assert not violations, "UI jargon violations:\n" + "\n".join(sorted(violations))


def test_static_assets_exist():
    """The vendored assets exist and their versions match README.md."""
    readme = (BASE_DIR / "README.md").read_text(encoding="utf-8")
    mismatches = []
    for name, version in (("htmx", "2.0.10"), ("alpine", "3.17.6")):
        relative = f"static/lib/{name}.min.js"
        path = BASE_DIR / relative
        assert path.is_file(), f"Missing {relative}"
        javascript = path.read_text(encoding="utf-8")
        assert re.search(rf'''\bversion:\s*["']{re.escape(version)}["']''', javascript), (
            f"{relative} does not contain version {version}"
        )
        documented = re.search(rf"`(\d+\.\d+\.\d+)`, `{re.escape(relative)}`", readme)
        if documented is None or documented.group(1) != version:
            mismatches.append(f"{relative}: README={documented.group(1) if documented else 'missing'}, file={version}")
    assert not mismatches, "\n".join(mismatches)


def test_summary_card_shows_toman_once():
    from django.template.loader import render_to_string

    html = render_to_string("components/summary_card.html", {
        "label": "موجودی بانک و صندوق",
        "amount": 15_150_000,
        "unit": "toman",
    })
    assert html.count("تومان") == 1
    assert "۱٬۵۱۵٬۰۰۰" in html


def test_display_separators_do_not_change_format_money():
    from apps.core.templatetags.hesabb_tags import fa_amount, fa_money, fa_qty
    from apps.core.types import format_money

    assert fa_amount(-15_150_004) == "−۱٬۵۱۵٬۰۰۰ (−۱۵٬۱۵۰٬۰۰۴ ریال)"  # U+2212; not a whole toman (2026-12-13)
    assert fa_money(15_150_004) == "۱٬۵۱۵٬۰۰۰ تومان (۱۵٬۱۵۰٬۰۰۴ ریال)"
    assert fa_qty(1_234_567) == "۱٬۲۳۴٫۵۶۷"
    assert format_money(15_150_004) == "۱,۵۱۵,۰۰۰ تومان (۱۵,۱۵۰,۰۰۴ ریال)"


def test_dashboard_invoice_link_uses_named_url():
    dashboard = (BASE_DIR / "templates/core/dashboard.html").read_text(encoding="utf-8")
    assert '{% url "commerce:invoice_list" as invoice_list_url %}' in dashboard
    assert 'action_url=invoice_list_url action_label="همهٔ فاکتورها"' in dashboard


def test_all_templates_compile():
    from django.template.loader import get_template

    roots = [BASE_DIR / "templates", *(Path(app.path) / "templates" for app in django_apps.get_app_configs() if app.name.startswith("apps."))]
    failures = []
    for root in roots:
        for path in sorted(root.rglob("*.html")):
            try:
                get_template(path.relative_to(root).as_posix())
            except Exception as error:
                failures.append(f"{path.relative_to(BASE_DIR)}: {error}")
    assert not failures, "\n".join(failures)


def test_fix21_manifest_storage_and_sw_version():
    """ManifestStaticFilesStorage enabled and sw.js cache name includes app version."""
    storages = getattr(settings, "STORAGES", {})
    backend = storages.get("staticfiles", {}).get("BACKEND", "")
    assert "ManifestStaticFilesStorage" in backend
    sw_text = (BASE_DIR / "static" / "sw.js").read_text(encoding="utf-8")
    app_ver = getattr(settings, "APP_VERSION", "")
    assert app_ver and app_ver in sw_text


@pytest.mark.django_db
def test_navigation_distinct_content(client, manager_user):
    """Menu items that share a view must show different content (Fix-5a-b item 4)."""
    from apps.commerce.models import Invoice, Party
    from apps.treasury.models import FinancialAccount
    from apps.treasury.services import create_financial_account

    biz = _setup_ui_env("p5a-distinct", manager_user, ROLE_MANAGER)
    fy = biz.fiscal_years.get()
    alice = Party.objects.create(business=biz, name="آلیس مشتری", phone="09120000001")
    bob = Party.objects.create(business=biz, name="باب تأمین‌کننده", is_customer=False, is_vendor=True)
    inv_alice = Invoice.objects.create(business=biz, fiscal_year=fy, party=alice,
                                       invoice_type=Invoice.TYPE_SALES, effective_date=fy.start_date,
                                       created_by=manager_user)
    inv_bob = Invoice.objects.create(business=biz, fiscal_year=fy, party=bob,
                                     invoice_type=Invoice.TYPE_PURCHASE, effective_date=fy.start_date,
                                     created_by=manager_user)
    cash = create_financial_account(business=biz, account_type=FinancialAccount.TYPE_CASH,
                                    name="صندوق اصلی", actor=manager_user)
    bank = create_financial_account(business=biz, account_type=FinancialAccount.TYPE_BANK,
                                    name="بانک ملت", actor=manager_user)

    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    def main_of(resp):
        html = resp.content.decode()
        return html.split("<main", 1)[1].split("</main>", 1)[0]

    def page(name, **params):
        resp = client.get(reverse(name), params)
        assert resp.status_code == 200, (name, params, resp.status_code)
        return resp

    # Debtors vs creditors (both persons have only drafts, so neither appears)
    assert bob.name not in main_of(page("commerce:party_list", balance="debtor"))
    assert alice.name not in main_of(page("commerce:party_list", balance="creditor"))

    # Return picker: drafts excluded, helper text shown, return link only
    picker = page("commerce:invoice_list", type="sales", pick="return")
    assert inv_alice not in list(picker.context["invoices"])
    assert "فاکتوری را که می‌خواهید برگشت بزنید انتخاب کنید" in picker.content.decode()

    # Search: party name, phone and invoice number
    assert list(page("commerce:invoice_list", q="آلیس").context["invoices"]) == [inv_alice]
    assert list(page("commerce:invoice_list", q="۰۹۱۲۰۰۰۰۰۰۱").context["invoices"]) == [inv_alice]
    assert inv_bob not in list(page("commerce:invoice_list", q="آلیس").context["invoices"])

    # Bank vs cash
    bank_rows = [r["obj"] for r in page("treasury:account_list", type="bank").context["account_rows"]]
    cash_rows = [r["obj"] for r in page("treasury:account_list", type="cash").context["account_rows"]]
    assert bank_rows == [bank] and cash_rows == [cash]
    turnover = page("treasury:account_list", pick="turnover").content.decode()
    assert "حساب را انتخاب کنید" in turnover
    assert reverse("treasury:account_turnover", args=[cash.id]) in turnover

    # Income statement vs balance sheet
    income = main_of(page("reporting:management", section="income"))
    balance = main_of(page("reporting:management", section="balance"))
    assert "ترازنامه" not in income and "سود و زیان" in income
    assert "ترازنامه" in balance and "صورت سود و زیان" not in balance

    # Sales vs purchase report
    sales = main_of(page("reporting:sales_purchase", kind="sales"))
    purchase = main_of(page("reporting:sales_purchase", kind="purchase"))
    assert "گزارش فروش" in sales and "خالص خرید" not in sales
    assert "گزارش خرید" in purchase and "خالص فروش" not in purchase

    # Kardex picker
    kardex = page("inventory:item_list", pick="kardex").content.decode()
    assert "کالا را انتخاب کنید" in kardex


def test_negative_policy_option_values_are_codes():
    """<option value> of policy selects must be model codes, never Persian labels."""
    html = (BASE_DIR / "templates/treasury/accounts.html").read_text(encoding="utf-8")
    assert 'value="allow_with_warning"' in html
    assert 'value="اجازه بده با هشدار"' not in html


def test_collectstatic_with_manifest_storage(tmp_path, settings):
    """collectstatic must succeed with ManifestStaticFilesStorage (no unresolvable @import/url)."""
    from django.core.management import call_command

    settings.STATIC_ROOT = tmp_path / "collected"
    call_command("collectstatic", interactive=False, verbosity=0)
    assert (tmp_path / "collected" / "staticfiles.json").exists()
    assert not (BASE_DIR / "static/css/input.css").exists(), "Tailwind source must live outside static/"


def test_active_nav_item_uses_query_params():
    """The active menu item (page title + open sidebar section) follows the query string."""
    from django.http import QueryDict

    from apps.core.navigation import build_navigation_context
    from apps.core.permissions import ALL_PERMISSIONS

    perms = set(ALL_PERMISSIONS)

    def active(view, query):
        ctx = build_navigation_context(perms, current_view_name=view, current_query=QueryDict(query))
        return ctx["active_nav_section_id"], ctx["active_nav_item_label"]

    assert active("commerce:invoice_list", "type=purchase") == ("purchase", "فهرست فاکتورهای خرید")
    assert active("commerce:invoice_list", "type=sales&q=x") == ("sales", "فهرست فاکتورهای فروش")
    assert active("commerce:invoice_list", "type=sales&pick=return") == ("sales", "برگشت از فروش (انتخاب فاکتور)")
    assert active("commerce:party_list", "balance=creditor") == ("purchase", "بستانکاران")
    assert active("reporting:management", "section=balance") == ("reports", "ترازنامه")
    assert active("treasury:tx_create", "tx_type=receipt") == ("treasury", "دریافت")
    assert active("commerce:invoice_list", "")[1] == ""


@pytest.mark.django_db
def test_page_title_is_not_always_dashboard(client, manager_user):
    """Non-dashboard pages must not show «پیشخوان» as their header title."""
    biz = _setup_ui_env("p5a-title", manager_user, ROLE_MANAGER)
    client.force_login(manager_user)
    session = client.session
    session["active_business_id"] = biz.id
    session.save()

    html = client.get(reverse("commerce:party_list"), {"balance": "creditor"}).content.decode()
    assert re.search(r"<h1[^>]*>\s*بستانکاران\s*</h1>", html)
    assert not re.search(r"<h1[^>]*>\s*پیشخوان\s*</h1>", html)
    dashboard = client.get(reverse("core:dashboard")).content.decode()
    assert re.search(r"<h1[^>]*>\s*پیشخوان\s*</h1>", dashboard)
